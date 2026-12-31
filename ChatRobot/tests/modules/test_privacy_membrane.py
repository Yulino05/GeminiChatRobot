"""单向隐私膜（PrivacyMembrane）与 ReplyPipeline 裁剪接入离线单元测试。"""

from __future__ import annotations

import asyncio
import random
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import tests  # noqa: F401
from actions import ActionRegistry
from core.changelog_tool import ChangelogManager
from core.config import KNOWLEDGE_PROMPT_PATH, Settings
from core.content_assets import (
    CatchphraseManager,
    MemeManager,
    PersonaLoreManager,
    StickerManager,
)
from core.context_attention import ContextAttentionEngine
from core.knowledge import KnowledgeMaintainer
from core.llm import ChatReplyResult
from core.memory import (
    MemoryStore,
    PrivacyMembrane,
    ScopedMemoryContext,
    render_living_memory_tail,
)
from core.owner_memory import OwnerMemoryService
from core.pacing import BotPeerBreaker, DynamicInterjectionTracker, GroupCooldown
from core.persona import DialogueCueRenderer, PhysicalSignal, StateEngine
from core.protocol import (
    AdapterCapabilities,
    IncomingMessage,
    MemoryReadScope,
    SessionScope,
    derive_channel_profile,
)
from core.reply_pipeline import ReplyPipeline
from core.trigger_policy import TriggerPolicy
from skills import SkillRegistry
from tests.support import StubChannelAdapter, make_test_env

PRIVATE_TABLES: tuple[str, ...] = (
    "user_profiles",
    "user_relations",
    "owner_memories",
    "session_memes",
    "memory_candidates",
    "deep_memories",
    "prospective_notes",
    "relation_state",
)


def _make_stub_adapter(platform_name: str, *, is_public: bool) -> StubChannelAdapter:
    return StubChannelAdapter(
        AdapterCapabilities(
            supports_proactive=not is_public,
            proactive_window_hours=None if is_public else 24,
            supports_markdown=False,
            is_public_channel=is_public,
        ),
        platform_name=platform_name,
    )


def _build_pipeline_stub(
    root: Path,
    store: MemoryStore,
    captured_calls: list[dict[str, Any]],
    *,
    attach_membrane: bool = True,
) -> tuple[Any, ReplyPipeline]:
    env_path = root / ".env"
    env_path.write_text(
        "BOT_NAME=极其猫\n"
        "INJECT_PROFILES_MODE=full\n"
        "ENABLE_MEMORY_PULL_TOOLS=false\n"
        "ENABLE_OWNER_MEMORY=true\n"
        "ENABLE_PERSONA_LORE=true\n"
        "PROMPT_PROFILE=full\n"
        "ENABLE_NATIVE_MULTITURN=false\n",
        encoding="utf-8",
    )
    cfg = Settings(
        env_path=env_path,
        runtime_dir=root / "runtime",
        logs_dir=root / "logs",
    )
    cfg.owner_users = {"qq:user:10001"}
    cfg.admin_users = {"qq:user:10001"}
    cfg.reply_delay_range = (0.0, 0.0)
    cfg.followup_delay_range = (0.0, 0.0)
    cfg.sticker_reply_probability = 0.0
    cfg.catchphrase_probability = 0.0
    cfg.enable_reply_anti_repeat = False

    lore_file = root / "lore.json"
    lore_file.write_text(
        '[{"keywords": ["夜宵"], "text": "夜里听到夜宵会竖起耳朵"}]',
        encoding="utf-8",
    )
    memes_file = root / "memes.json"
    memes_file.write_text("[]", encoding="utf-8")
    cp_file = root / "catchphrases.txt"
    cp_file.write_text("", encoding="utf-8")
    changelog_file = root / "UPDATELOG.md"
    changelog_file.write_text("## v0.6.4\n- 隐私膜测试\n", encoding="utf-8")

    state_engine = StateEngine(
        store.db,
        rng=random.Random(42),
    )
    renderer = DialogueCueRenderer(cfg.dialogue_cue_template_path)
    owner_service = OwnerMemoryService(
        cfg=cfg,
        memory=store,
        llm=cast(Any, SimpleNamespace()),
        spawn_task=lambda c: c.close(),
    )
    locks: dict[str, asyncio.Lock] = {}

    async def _fake_chat_reply_with_tools(**kwargs: Any) -> ChatReplyResult:
        captured_calls.append(kwargs)
        return ChatReplyResult(text="测试回复喵", thinking_level="low", latency_sec=0.01)

    async def _noop_wait_delay(*args: Any, **kwargs: Any) -> None:
        del args, kwargs

    def _build_signal(
        *,
        session_id: str,
        user_id: str,
        text: str,
        now_ts: int,
        adapter: Any,
        burst_count: int = 1,
        has_images: bool = False,
        is_reply_or_followup: bool = False,
        is_direct_call: bool = False,
    ) -> PhysicalSignal:
        del has_images
        return PhysicalSignal(
            session_id=session_id,
            user_id=user_id,
            text=text,
            now_ts=now_ts,
            burst_count=burst_count,
            is_reply_or_followup=is_reply_or_followup,
            is_owner_dm=(session_id == "qq:dm:10001"),
            is_public_channel=bool(adapter.capabilities.is_public_channel),
            is_direct_call=is_direct_call,
        )

    def _build_owner_ctx(
        *,
        session_id: str,
        dm_peer_user_id: str,
        is_private: bool,
        active_uids: set[str],
        query_text: str,
    ) -> str:
        del session_id
        if is_private:
            if dm_peer_user_id not in cfg.owner_users:
                return ""
            return owner_service.build_prompt_context(
                [dm_peer_user_id],
                is_private=True,
                owner_present=True,
                current_text=query_text,
            )
        return owner_service.build_prompt_context(
            list(cfg.owner_users),
            is_private=False,
            owner_present=bool(active_uids & cfg.owner_users),
            current_text=query_text,
        )

    async def _send_text(
        adapter: Any,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: str | None = None,
    ) -> str | None:
        return await adapter.send_text(
            target_id=target_id,
            text=text,
            is_private=is_private,
            reply_message_id=reply_message_id,
        )

    async def _try_tools(**kwargs: Any) -> bool:
        del kwargs
        return False

    brain_stub = SimpleNamespace(
        cfg=cfg,
        memory=store,
        fixed_system_prefix="【固定前缀系统指令：跨轮缓存不可变】",
        _muted_sessions=set(),
        _reply_count=0,
        _is_owner=lambda uid: uid in cfg.owner_users,
        _is_admin=lambda uid: uid in cfg.admin_users,
        _get_session_lock=lambda sid: locks.setdefault(sid, asyncio.Lock()),
        http_client=None,
        _resolve_quoted_message=lambda *a, **kw: asyncio.sleep(0, result=("", [])),
        attention=ContextAttentionEngine(),
        _build_owner_memory_context=_build_owner_ctx,
        skills=SkillRegistry(),
        persona_lore=PersonaLoreManager(lore_file),
        memes=MemeManager(memes_file),
        knowledge_maintainer=SimpleNamespace(search=lambda *a, **kw: []),
        _trigger_policy=SimpleNamespace(
            build_physical_signal=_build_signal,
            wait_reply_delay=_noop_wait_delay,
        ),
        state_engine=state_engine,
        dialogue_renderer=renderer,
        changelog=ChangelogManager(changelog_file),
        _is_self_reflection_query=lambda _: False,
        _build_self_knowledge_context=lambda **_: "",
        _is_question_mode=lambda _: False,
        _roll_available_stickers=lambda _: [],
        stickers=StickerManager(root / "stickers"),
        catchphrases=CatchphraseManager(cp_file),
        actions=ActionRegistry(),
        llm=SimpleNamespace(chat_reply_with_tools=_fake_chat_reply_with_tools),
        _try_execute_tool_calls=_try_tools,
        _send_via_adapter_text=_send_text,
        _send_via_adapter_image=lambda *a, **kw: asyncio.sleep(0, result=None),
        cooldown=GroupCooldown(),
        interjection=DynamicInterjectionTracker(),
        listening_window=SimpleNamespace(renew_direct_if_active=lambda *a, **kw: None),
        peer_breaker=BotPeerBreaker(),
        global_attention=None,
    )
    if attach_membrane:
        brain_stub.privacy_membrane = PrivacyMembrane(store)
    pipeline = ReplyPipeline(cast(Any, brain_stub))
    return brain_stub, pipeline


class TestPrivacyMembrane(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.store = MemoryStore(self.root / "privacy_membrane.db")
        self.membrane = PrivacyMembrane(self.store)
        self.t0 = 1_770_500_000
        self._seed_multi_domain_data()

    def tearDown(self) -> None:
        self.store.close()
        self._tmpdir.cleanup()

    def _seed_multi_domain_data(self) -> None:
        grp_a = "qq:group:100001"
        grp_b = "qq:group:200002"
        owner_dm = "qq:dm:10001"
        owner_uid = "qq:user:10001"
        user_a = "qq:user:20001"
        user_b = "qq:user:20002"

        self.store.upsert_user_profile(grp_a, user_a, "卡丘", "熬夜打捞王", traits="热心")
        self.store.upsert_user_profile(grp_a, user_b, "小明", "机甲涂装师", traits="慢性子")
        self.store.upsert_relation(grp_a, user_a, user_b, "固定打捞双排搭档")
        self.store.upsert_user_profile(grp_b, user_a, "卡丘", "乙群潜水员", traits="安静")
        self.store.upsert_user_profile(owner_dm, owner_uid, "主公", "喜欢手冲咖啡", traits="温和")

        self.store.upsert_meme(grp_a, "甲群暗号", "只有甲群懂的内部梗")

        self.store.upsert_owner_memory(
            owner_id=owner_uid,
            category="偏好",
            content="主人喜欢喝桂花拿铁",
            share_in_group=True,
        )
        self.store.upsert_owner_memory(
            owner_id=owner_uid,
            category="近况",
            content="主人下周二有私密体检安排",
            share_in_group=False,
        )

        ca_1 = self.store.living.upsert_memory_candidate(
            grp_a, "甲群周五晚组队跑商", subject_user_id=user_a, now_ts=self.t0
        )
        ca_revoked = self.store.living.upsert_memory_candidate(
            grp_a, "已撤回的甲群旧秘密", subject_user_id=user_a, now_ts=self.t0
        )
        cb_1 = self.store.living.upsert_memory_candidate(
            grp_b, "乙群周末举办摄影赛", subject_user_id=user_b, now_ts=self.t0
        )
        cdm_1 = self.store.living.upsert_memory_candidate(
            owner_dm, "主人书桌换了暖光台灯", subject_user_id=owner_uid, now_ts=self.t0
        )
        assert ca_1 and ca_revoked and cb_1 and cdm_1
        self.store.living.promote_candidate_to_deep_memory(ca_1, now_ts=self.t0 + 1)
        rev_dm_id = self.store.living.promote_candidate_to_deep_memory(
            ca_revoked, now_ts=self.t0 + 1
        )
        assert rev_dm_id is not None
        self.store.living.revoke_deep_memory(rev_dm_id, reason="撤回测试", now_ts=self.t0 + 2)
        self.store.living.promote_candidate_to_deep_memory(cb_1, now_ts=self.t0 + 1)
        self.store.living.promote_candidate_to_deep_memory(cdm_1, now_ts=self.t0 + 1)

        self.store.living.add_prospective_note(
            grp_a, "问问卡丘打捞船修好没", topic_hint="跑商", now_ts=self.t0
        )
        self.store.living.add_prospective_note(
            grp_b, "提醒乙群交摄影作品", topic_hint="摄影", now_ts=self.t0
        )
        self.store.living.add_prospective_note(
            owner_dm, "问主人新台灯护不护眼", topic_hint="台灯", now_ts=self.t0
        )
        self.store.living.record_relation_interaction(
            grp_a, user_a, affinity_delta=0.13, friction_delta=0.27, now_ts=self.t0
        )
        self.store.living.record_relation_interaction(
            grp_b, user_b, affinity_delta=0.08, now_ts=self.t0
        )
        self.store.living.record_relation_interaction(
            owner_dm, owner_uid, affinity_delta=0.15, now_ts=self.t0
        )

        self.store.timeline.add_event(
            event_type="bili_comment",
            first_person_summary="在公开视频评论区聊了飞船引擎音效",
            sanitized_source_platform="public",
            timestamp=self.t0 + 10,
        )
        self.store.timeline.add_event(
            event_type="chat_highlight",
            first_person_summary="在甲群听大家吐槽跑商翻车私密趣事",
            sanitized_source_platform="qq",
            timestamp=self.t0 + 20,
        )
        self.store.timeline.add_event(
            event_type="daily_diary",
            first_person_summary="夜间私密自省日记原文",
            sanitized_source_platform="internal",
            timestamp=self.t0 + 30,
        )

    def _make_qq_pending_item(
        self,
        pipeline: ReplyPipeline,
        adapter: StubChannelAdapter,
        *,
        sid: str,
        uid: str,
        mid: str,
        now_ts: int,
    ) -> Any:
        msg = IncomingMessage(
            platform="qq",
            session_id=sid,
            target_id="888001",
            user_id=uid,
            self_id="qq:user:99999",
            message_id=mid,
            nickname="卡丘",
            text="暮暮 今晚聊聊天",
            display_content="暮暮 今晚聊聊天",
            is_private=False,
            is_at_bot=True,
            created_at=now_ts,
        )
        return pipeline.make_pending_item(
            adapter, msg, msg.display_content, row_id=9999, is_direct=True
        )

    def _reset_deterministic_cue(self, store: MemoryStore, brain_stub: Any, sid: str) -> None:
        store.clear_session_messages(sid)
        brain_stub.state_engine._rng = random.Random(7)
        with store.db.conn:
            store.db.conn.execute("UPDATE global_state SET last_cue_id = '' WHERE id = 1")

    def test_public_readonly_scope_strips_private_fields_and_keeps_public_timeline(self) -> None:
        pub_caps = AdapterCapabilities(is_public_channel=True)
        pub_scope = SessionScope(
            platform="bilibili",
            session_id="bilibili:thread:t_pub_01",
            target_id="t_pub_01",
            is_private=False,
            is_public_channel=True,
        )
        pub_ctx = self.membrane.assemble(
            scope=pub_scope,
            capabilities=pub_caps,
            profile_user_ids=["qq:user:20001"],
            owner_user_ids=["qq:user:10001"],
            now_ts=self.t0 + 50,
        )
        self.assertIsInstance(pub_ctx, ScopedMemoryContext)
        self.assertEqual(pub_ctx.read_scope, MemoryReadScope.PUBLIC_READONLY)
        self.assertEqual(pub_ctx.profiles, ())
        self.assertEqual(pub_ctx.relations, ())
        self.assertEqual(pub_ctx.owner_memory_context, "")
        self.assertEqual(pub_ctx.deep_memories, ())
        self.assertEqual(pub_ctx.prospective_notes, ())
        self.assertEqual(pub_ctx.relation_states, ())
        self.assertFalse(pub_ctx.allow_lore)
        self.assertFalse(pub_ctx.allow_session_memes)
        self.assertEqual(
            [ev.sanitized_source_platform for ev in pub_ctx.timeline_events],
            ["public"],
        )
        self.assertIn("飞船引擎音效", pub_ctx.timeline_events[0].first_person_summary)

    def test_group_scope_only_isolates_sessions_and_flows_public_timeline_one_way(self) -> None:
        priv_caps = AdapterCapabilities(supports_proactive=True, is_public_channel=False)
        grp_a_scope = SessionScope(
            platform="qq",
            session_id="qq:group:100001",
            target_id="100001",
            is_private=False,
            is_public_channel=False,
        )
        grp_a_ctx = self.membrane.assemble(
            scope=grp_a_scope,
            capabilities=priv_caps,
            profile_user_ids=["qq:user:20001", "qq:user:20002"],
            exclude_speaker_user_ids=["qq:user:20001"],
            owner_user_ids=["qq:user:10001"],
            now_ts=self.t0 + 50,
        )
        self.assertEqual(grp_a_ctx.read_scope, MemoryReadScope.SCOPE_ONLY)
        self.assertEqual([p.user_id for p in grp_a_ctx.profiles], ["qq:user:20002"])
        self.assertEqual(len(grp_a_ctx.relations), 1)
        self.assertIn("桂花拿铁", grp_a_ctx.owner_memory_context)
        self.assertNotIn("私密体检安排", grp_a_ctx.owner_memory_context)
        self.assertEqual([m.content for m in grp_a_ctx.deep_memories], ["甲群周五晚组队跑商"])
        self.assertEqual(
            [n.content for n in grp_a_ctx.prospective_notes],
            ["问问卡丘打捞船修好没"],
        )
        self.assertEqual([r.user_id for r in grp_a_ctx.relation_states], ["qq:user:20001"])
        self.assertTrue(grp_a_ctx.allow_lore)
        self.assertTrue(grp_a_ctx.allow_session_memes)
        self.assertIn("public", {ev.sanitized_source_platform for ev in grp_a_ctx.timeline_events})

    def test_owner_dm_full_private_includes_private_owner_memory_without_group_leak(self) -> None:
        priv_caps = AdapterCapabilities(supports_proactive=True, is_public_channel=False)
        dm_scope = SessionScope(
            platform="qq",
            session_id="qq:dm:10001",
            target_id="10001",
            is_private=True,
            is_public_channel=False,
        )
        dm_ctx = self.membrane.assemble(
            scope=dm_scope,
            capabilities=priv_caps,
            profile_user_ids=["qq:user:10001"],
            owner_user_ids=["qq:user:10001"],
            dm_peer_user_id="qq:user:10001",
            now_ts=self.t0 + 50,
        )
        self.assertEqual(dm_ctx.read_scope, MemoryReadScope.FULL_PRIVATE)
        self.assertEqual([p.user_id for p in dm_ctx.profiles], ["qq:user:10001"])
        self.assertEqual(dm_ctx.relations, ())
        self.assertIn("桂花拿铁", dm_ctx.owner_memory_context)
        self.assertIn("私密体检安排", dm_ctx.owner_memory_context)
        self.assertEqual([m.content for m in dm_ctx.deep_memories], ["主人书桌换了暖光台灯"])
        self.assertEqual(
            [n.content for n in dm_ctx.prospective_notes],
            ["问主人新台灯护不护眼"],
        )
        self.assertEqual([r.user_id for r in dm_ctx.relation_states], ["qq:user:10001"])
        self.assertIn("public", {ev.sanitized_source_platform for ev in dm_ctx.timeline_events})

    def test_public_readonly_assemble_executes_zero_private_table_queries(self) -> None:
        pub_adapter = _make_stub_adapter("bilibili", is_public=True)
        pub_scope = SessionScope(
            platform="bilibili",
            session_id="bilibili:thread:t_zero_sql",
            target_id="t_zero_sql",
            is_private=False,
            is_public_channel=True,
        )
        owner_builder_calls = 0

        def _counting_owner_builder() -> str:
            nonlocal owner_builder_calls
            owner_builder_calls += 1
            return "绝不应被调用"

        sql_statements: list[str] = []
        self.store.db.conn.set_trace_callback(sql_statements.append)
        try:
            with (
                patch.object(
                    self.store, "get_profiles_for_users", wraps=self.store.get_profiles_for_users
                ) as m_prof,
                patch.object(
                    self.store, "get_session_profiles", wraps=self.store.get_session_profiles
                ) as m_sprof,
                patch.object(
                    self.store, "get_relations_for_users", wraps=self.store.get_relations_for_users
                ) as m_rel,
                patch.object(
                    self.store, "get_owner_memories", wraps=self.store.get_owner_memories
                ) as m_owner,
                patch.object(
                    self.store.living,
                    "get_active_deep_memories",
                    wraps=self.store.living.get_active_deep_memories,
                ) as m_deep,
                patch.object(
                    self.store.living,
                    "get_active_prospective_notes",
                    wraps=self.store.living.get_active_prospective_notes,
                ) as m_notes,
                patch.object(
                    self.store.living,
                    "get_relation_states_for_users",
                    wraps=self.store.living.get_relation_states_for_users,
                ) as m_rstate,
            ):
                ctx = self.membrane.assemble(
                    scope=pub_scope,
                    capabilities=pub_adapter.capabilities,
                    channel_profile=derive_channel_profile(pub_adapter.capabilities, pub_scope),
                    profile_user_ids=["qq:user:20001"],
                    relation_user_ids=["qq:user:20001"],
                    state_user_ids=["qq:user:20001"],
                    owner_memory_builder=_counting_owner_builder,
                    now_ts=self.t0 + 60,
                )
                self.assertEqual(ctx.read_scope, MemoryReadScope.PUBLIC_READONLY)
                self.assertEqual(owner_builder_calls, 0)
                self.assertEqual(m_prof.call_count, 0)
                self.assertEqual(m_sprof.call_count, 0)
                self.assertEqual(m_rel.call_count, 0)
                self.assertEqual(m_owner.call_count, 0)
                self.assertEqual(m_deep.call_count, 0)
                self.assertEqual(m_notes.call_count, 0)
                self.assertEqual(m_rstate.call_count, 0)
        finally:
            self.store.db.conn.set_trace_callback(None)

        lowered_sql = "\n".join(sql_statements).lower()
        for priv_tbl in PRIVATE_TABLES:
            self.assertNotIn(priv_tbl, lowered_sql)

    async def test_reply_pipeline_public_flush_executes_zero_private_sql_and_leaks_no_secrets(
        self,
    ) -> None:
        pub_adapter = _make_stub_adapter("bilibili", is_public=True)
        captured_calls: list[dict[str, Any]] = []
        _stub, pipeline = _build_pipeline_stub(self.root, self.store, captured_calls)
        msg = IncomingMessage(
            platform="bilibili",
            session_id="bilibili:thread:t_zero_sql",
            target_id="t_zero_sql",
            user_id="bilibili:user:33333",
            self_id="bilibili:user:99999",
            message_id="bili-m-1",
            nickname="路人观众",
            text="夜宵时间聊聊飞船引擎音效",
            display_content="夜宵时间聊聊飞船引擎音效",
            is_private=False,
            is_at_bot=True,
            created_at=self.t0 + 70,
        )
        row_id = self.store.save_message(
            session_id=msg.session_id,
            message_id=msg.message_id,
            user_id=msg.user_id,
            nickname=msg.nickname,
            role="user",
            content=msg.display_content,
            created_at=msg.created_at,
        )
        pending_item = pipeline.make_pending_item(
            pub_adapter, msg, msg.display_content, row_id, is_direct=True
        )

        flush_sql: list[str] = []
        self.store.db.conn.set_trace_callback(flush_sql.append)
        try:
            await pipeline.flush_burst(msg.session_id, [pending_item])
        finally:
            self.store.db.conn.set_trace_callback(None)

        lowered_flush_sql = "\n".join(flush_sql).lower()
        for priv_tbl in PRIVATE_TABLES:
            self.assertNotIn(priv_tbl, lowered_flush_sql)

        self.assertEqual(len(captured_calls), 1)
        pub_call = captured_calls[0]
        self.assertEqual(pub_call["profiles"], [])
        self.assertEqual(pub_call["relations"], [])
        self.assertEqual(pub_call["owner_memory_context"], "")
        blob = repr(pub_call)
        for secret in (
            "桂花拿铁",
            "私密体检安排",
            "甲群周五晚组队跑商",
            "问问卡丘打捞船修好没",
            "竖起耳朵",
            "甲群暗号",
            "跑商翻车私密趣事",
            "夜间私密自省日记原文",
        ):
            self.assertNotIn(secret, blob)
        self.assertIn("飞船引擎音效", pub_call["dynamic_tail_cue"])

    async def test_empty_living_tables_keep_prompt_byte_identical_with_relation_scalars(
        self,
    ) -> None:
        with make_test_env() as env:
            sid = "qq:group:888001"
            uid = "qq:user:20001"
            now_base = int(time.time())
            captured_calls: list[dict[str, Any]] = []
            brain_stub, pipeline = _build_pipeline_stub(
                env.root,
                env.store,
                captured_calls,
                attach_membrane=False,
            )

            self._reset_deterministic_cue(env.store, brain_stub, sid)
            await pipeline.flush_burst(
                sid,
                [
                    self._make_qq_pending_item(
                        pipeline, env.adapter, sid=sid, uid=uid, mid="m-empty-1", now_ts=now_base
                    )
                ],
            )
            baseline = captured_calls[-1]

            rel_state = env.store.living.record_relation_interaction(
                sid,
                uid,
                affinity_delta=0.13,
                friction_delta=0.27,
                now_ts=now_base,
            )
            assert rel_state is not None
            self._reset_deterministic_cue(env.store, brain_stub, sid)
            await pipeline.flush_burst(
                sid,
                [
                    self._make_qq_pending_item(
                        pipeline, env.adapter, sid=sid, uid=uid, mid="m-empty-2", now_ts=now_base
                    )
                ],
            )
            with_relation_only = captured_calls[-1]

            self.assertEqual(
                with_relation_only["system_instruction_override"],
                baseline["system_instruction_override"],
            )
            self.assertEqual(
                with_relation_only["dynamic_tail_cue"],
                baseline["dynamic_tail_cue"],
            )
            self.assertNotIn("0.13", repr(with_relation_only))
            self.assertNotIn("0.27", repr(with_relation_only))
            self.assertNotIn("0.03", repr(with_relation_only))

    async def test_populated_living_memory_appends_bounded_tail_without_mutating_prefix(
        self,
    ) -> None:
        with make_test_env() as env:
            sid = "qq:group:888001"
            uid = "qq:user:20001"
            now_base = int(time.time())
            captured_calls: list[dict[str, Any]] = []
            brain_stub, pipeline = _build_pipeline_stub(
                env.root,
                env.store,
                captured_calls,
                attach_membrane=False,
            )

            self._reset_deterministic_cue(env.store, brain_stub, sid)
            await pipeline.flush_burst(
                sid,
                [
                    self._make_qq_pending_item(
                        pipeline, env.adapter, sid=sid, uid=uid, mid="m-base-1", now_ts=now_base
                    )
                ],
            )
            baseline = captured_calls[-1]

            env.store.living.record_relation_interaction(
                sid,
                uid,
                affinity_delta=0.13,
                friction_delta=0.27,
                now_ts=now_base,
            )
            distinct_deep_topics = (
                "平时周末喜欢研究手冲耶加雪菲单品咖啡烘焙曲线",
                "下个月打算带着胶片单反去海边拍日出和礁石风景",
                "最近晚上在自学古典吉他指弹并整理和弦练习谱子",
                "书架上收藏了很多太空科幻小说和天文星图画册集",
            )
            for idx, topic in enumerate(distinct_deep_topics, start=1):
                cid = env.store.living.upsert_memory_candidate(
                    sid,
                    f"深层记忆事实条目：{topic}",
                    now_ts=now_base + idx,
                )
                assert cid is not None
                env.store.living.promote_candidate_to_deep_memory(cid, now_ts=now_base + 10 + idx)
            for idx in range(1, 4):
                env.store.living.add_prospective_note(
                    sid,
                    f"待跟进小纸条内容{idx}",
                    topic_hint=f"话题{idx}",
                    now_ts=now_base + 20 + idx,
                )

            self._reset_deterministic_cue(env.store, brain_stub, sid)
            await pipeline.flush_burst(
                sid,
                [
                    self._make_qq_pending_item(
                        pipeline,
                        env.adapter,
                        sid=sid,
                        uid=uid,
                        mid="m-populated-3",
                        now_ts=now_base,
                    )
                ],
            )
            populated = captured_calls[-1]

            self.assertEqual(
                populated["system_instruction_override"],
                baseline["system_instruction_override"],
            )
            tail = populated["dynamic_tail_cue"]
            self.assertTrue(tail.startswith(baseline["dynamic_tail_cue"] + "\n"))
            self.assertEqual(tail.count("深层记忆事实条目"), 3)
            self.assertEqual(tail.count("待跟进小纸条内容"), 2)
            self.assertNotIn("1.0", tail)
            self.assertNotIn("0.13", tail)
            self.assertNotIn("0.27", tail)

    def test_render_living_memory_tail_returns_empty_for_public_readonly_scope(self) -> None:
        sid = "qq:group:100001"
        pub_dummy = ScopedMemoryContext(
            read_scope=MemoryReadScope.PUBLIC_READONLY,
            profiles=(),
            relations=(),
            owner_memory_context="",
            deep_memories=tuple(self.store.living.get_active_deep_memories(sid)),
            prospective_notes=tuple(self.store.living.get_active_prospective_notes(sid)),
            relation_states=(),
            timeline_events=(),
            allow_lore=False,
            allow_session_memes=False,
        )
        self.assertEqual(render_living_memory_tail(pub_dummy), "")

    def test_privacy_membrane_filters_tombstoned_timeline_and_owner_memories_with_zero_public_private_sql(
        self,
    ) -> None:
        # 撤回既有公域时间线事件，并新增一条未撤回的公域事件
        existing_pub = [
            ev
            for ev in self.store.timeline.get_recent_events(limit=20)
            if ev.sanitized_source_platform == "public"
        ]
        self.assertEqual(len(existing_pub), 1)
        self.assertTrue(self.store.revoke_timeline_event(existing_pub[0].id, now_ts=self.t0 + 60))
        keep_pub_id = self.store.timeline.add_event(
            event_type="bili_comment",
            first_person_summary="在公开视频评论区聊了新型航天服材质",
            sanitized_source_platform="public",
            timestamp=self.t0 + 61,
        )
        # 删除群聊可见的主人记忆“桂花拿铁”
        self.assertEqual(
            self.store.delete_owner_memory(["qq:user:10001"], "桂花拿铁", now_ts=self.t0 + 62),
            1,
        )

        pub_caps = AdapterCapabilities(is_public_channel=True)
        pub_scope = SessionScope(
            platform="bilibili",
            session_id="bilibili:thread:t_pub_tomb",
            target_id="t_pub_tomb",
            is_private=False,
            is_public_channel=True,
        )
        sql_statements: list[str] = []
        self.store.db.conn.set_trace_callback(sql_statements.append)
        try:
            pub_ctx = self.membrane.assemble(
                scope=pub_scope,
                capabilities=pub_caps,
                profile_user_ids=["qq:user:20001"],
                owner_user_ids=["qq:user:10001"],
                now_ts=self.t0 + 70,
            )
        finally:
            self.store.db.conn.set_trace_callback(None)

        lowered_sql = "\n".join(sql_statements).lower()
        for priv_tbl in PRIVATE_TABLES:
            self.assertNotIn(priv_tbl, lowered_sql)
        self.assertEqual([ev.id for ev in pub_ctx.timeline_events], [keep_pub_id])
        self.assertNotIn("飞船引擎音效", repr(pub_ctx.timeline_events))

        # 私域群聊同样不再召回被撤回时间线与已删主人记忆
        priv_caps = AdapterCapabilities(supports_proactive=True, is_public_channel=False)
        grp_scope = SessionScope(
            platform="qq",
            session_id="qq:group:100001",
            target_id="100001",
            is_private=False,
            is_public_channel=False,
        )
        grp_ctx = self.membrane.assemble(
            scope=grp_scope,
            capabilities=priv_caps,
            owner_user_ids=["qq:user:10001"],
            now_ts=self.t0 + 70,
        )
        self.assertNotIn("桂花拿铁", grp_ctx.owner_memory_context)
        self.assertNotIn("飞船引擎音效", repr(grp_ctx.timeline_events))

    def test_trigger_policy_build_self_knowledge_context_filters_tombstoned_diary_and_notes(
        self,
    ) -> None:
        km = KnowledgeMaintainer(
            self.root / "inst_self_ctx", KNOWLEDGE_PROMPT_PATH, persona_name="测试猫"
        )
        dec_keep = km.validate(
            {
                "reason_tag": "useful_reference",
                "action": "create",
                "category": "references",
                "title": "保留笔记",
                "content": "空间站停靠补给标准流程",
                "replace_target": None,
            },
            source_trust="high",
            source_ref="qq:group:100001",
        )
        dec_tomb_id = km.validate(
            {
                "reason_tag": "useful_reference",
                "action": "create",
                "category": "references",
                "title": "按ID屏蔽笔记",
                "content": "即将按 knowledge_notes 目标ID屏蔽的旧传闻",
                "replace_target": None,
            },
            source_trust="medium",
            source_ref="qq:group:100001",
        )
        dec_tomb_hash = km.validate(
            {
                "reason_tag": "useful_reference",
                "action": "create",
                "category": "references",
                "title": "按哈希屏蔽笔记",
                "content": "跨资产撤回后应同步屏蔽的知识正文",
                "replace_target": None,
            },
            source_trust="medium",
            source_ref="qq:group:100001",
        )
        note_keep = km.commit(dec_keep, now_ts=self.t0 + 100)
        note_tomb_id = km.commit(dec_tomb_id, now_ts=self.t0 + 101)
        note_tomb_hash = km.commit(dec_tomb_hash, now_ts=self.t0 + 102)
        assert note_keep and note_tomb_id and note_tomb_hash

        diary_keep = self.store.timeline.add_event(
            event_type="daily_diary",
            first_person_summary="今天和大家聊天很开心",
            sanitized_source_platform="internal",
            timestamp=self.t0 + 110,
        )
        diary_revoked = self.store.timeline.add_event(
            event_type="daily_diary",
            first_person_summary="这段日记应该被墓碑隐藏",
            sanitized_source_platform="internal",
            timestamp=self.t0 + 111,
        )
        self.assertTrue(self.store.revoke_timeline_event(diary_revoked, now_ts=self.t0 + 120))
        self.store.living.revoke_knowledge_note(note_tomb_id.id, "", now_ts=self.t0 + 121)

        # 通过撤回同正文 deep_memories 写入非空 content_hash 墓碑，跨资产屏蔽 note_tomb_hash
        c_cross = self.store.living.upsert_memory_candidate(
            "qq:dm:10001",
            note_tomb_hash.content,
            now_ts=self.t0 + 122,
        )
        assert c_cross is not None
        dm_cross = self.store.living.promote_candidate_to_deep_memory(c_cross, now_ts=self.t0 + 123)
        assert dm_cross is not None
        self.assertTrue(self.store.living.revoke_deep_memory(dm_cross, now_ts=self.t0 + 124))

        # 磁盘 markdown 文件严禁被物理删除
        self.assertTrue(note_tomb_id.file_path.is_file())
        self.assertTrue(note_tomb_hash.file_path.is_file())

        brain_stub = SimpleNamespace(
            memory=self.store,
            knowledge_maintainer=km,
        )
        policy = TriggerPolicy(cast(Any, brain_stub), runtime_ctx=cast(Any, SimpleNamespace()))

        owner_ctx = policy.build_self_knowledge_context(include_diary=True)
        self.assertIn("空间站停靠补给标准流程", owner_ctx)
        self.assertIn("今天和大家聊天很开心", owner_ctx)
        self.assertNotIn("这段日记应该被墓碑隐藏", owner_ctx)
        self.assertNotIn("按ID屏蔽笔记", owner_ctx)
        self.assertNotIn("按哈希屏蔽笔记", owner_ctx)

        group_ctx = policy.build_self_knowledge_context(include_diary=False)
        self.assertIn("保留笔记", group_ctx)
        self.assertNotIn("按ID屏蔽笔记", group_ctx)
        self.assertNotIn("按哈希屏蔽笔记", group_ctx)
        self.assertGreater(diary_keep, 0)

    def test_deep_memory_candidate_limit_private_pool_vs_public_zero_sql(self) -> None:
        sid = "qq:group:100001"
        for idx in range(1, 28):
            cid = self.store.living.upsert_memory_candidate(
                sid,
                f"候选语义池深层记忆条目编号_{idx:02d}",
                subject_user_id="qq:user:20001",
                now_ts=self.t0 + 200 + idx,
            )
            assert cid is not None
            self.store.living.promote_candidate_to_deep_memory(cid, now_ts=self.t0 + 300 + idx)

        priv_caps = AdapterCapabilities(supports_proactive=True, is_public_channel=False)
        grp_scope = SessionScope(
            platform="qq",
            session_id=sid,
            target_id="100001",
            is_private=False,
            is_public_channel=False,
        )

        # Default (deep_memory_candidate_limit=None) preserves deep_memory_limit=3
        default_ctx = self.membrane.assemble(
            scope=grp_scope,
            capabilities=priv_caps,
            now_ts=self.t0 + 400,
        )
        self.assertEqual(len(default_ctx.deep_memories), 3)

        # Candidate pool limit=24 fetches 24 active deep memories in private scope
        cand_ctx = self.membrane.assemble(
            scope=grp_scope,
            capabilities=priv_caps,
            deep_memory_candidate_limit=24,
            now_ts=self.t0 + 400,
        )
        self.assertEqual(len(cand_ctx.deep_memories), 24)

        # Candidate pool limit=0 skips query and returns empty tuple
        with patch.object(
            self.store.living,
            "get_active_deep_memories",
            wraps=self.store.living.get_active_deep_memories,
        ) as m_zero:
            zero_ctx = self.membrane.assemble(
                scope=grp_scope,
                capabilities=priv_caps,
                deep_memory_candidate_limit=0,
                now_ts=self.t0 + 400,
            )
            self.assertEqual(zero_ctx.deep_memories, ())
            self.assertEqual(m_zero.call_count, 0)

        # PUBLIC_READONLY remains physically short-circuited (0 private SQL queries) even when candidate_limit=24
        pub_caps = AdapterCapabilities(is_public_channel=True)
        pub_scope = SessionScope(
            platform="bilibili",
            session_id="bilibili:thread:t_pub_cand",
            target_id="t_pub_cand",
            is_private=False,
            is_public_channel=True,
        )
        sql_statements: list[str] = []
        self.store.db.conn.set_trace_callback(sql_statements.append)
        try:
            pub_ctx = self.membrane.assemble(
                scope=pub_scope,
                capabilities=pub_caps,
                deep_memory_candidate_limit=24,
                now_ts=self.t0 + 400,
            )
        finally:
            self.store.db.conn.set_trace_callback(None)

        self.assertEqual(pub_ctx.read_scope, MemoryReadScope.PUBLIC_READONLY)
        self.assertEqual(pub_ctx.deep_memories, ())
        lowered_sql = "\n".join(sql_statements).lower()
        for priv_tbl in PRIVATE_TABLES:
            self.assertNotIn(priv_tbl, lowered_sql)


if __name__ == "__main__":
    unittest.main()
