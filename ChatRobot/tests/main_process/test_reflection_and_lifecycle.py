"""MUAI 夜间反思、周度漂移与主动分享硬门禁单元测试。"""

from __future__ import annotations

import asyncio
import random
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from core.config import (
    DRIFT_CHECK_PROMPT_PATH,
    PROACTIVE_PROMPT_PATH,
    REFLECTION_PROMPT_PATH,
    VIDEO_WATCHER_PROMPT_PATH,
)
from core.memory import MemoryStore
from core.memory.living_memory_store import (
    CandidateConflictStatus,
    CandidateSourceKind,
    make_candidate_meta,
)
from core.memory.runtime_state_store import OutboundIntentStatus
from core.persona import (
    DRIFT_CHECK_SCHEMA,
    PROACTIVE_SCHEMA,
    REFLECTION_SCHEMA,
    InstanceManager,
    LifecycleScheduler,
    PhysicalSignal,
    ReflectionService,
    StateEngine,
    should_run_reflection,
    strip_markdown,
)
from core.persona.reflection import persist_reflection_hook_memory
from core.protocol import AdapterCapabilities
from tests.support import (
    FIXTURE_PERSONA_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    make_test_env,
)

_FORBIDDEN_PSYCH_RE = re.compile(r"本我|自我|超我|\b(?:Id|Ego|Superego)\b")
_FORBIDDEN_SLASH_COMMENT_RE = re.compile(r"(?m)(?:^|\s)//")
_FORBIDDEN_JSON_BLOCK_RE = re.compile(r"```\s*json\b", re.IGNORECASE)
_FORBIDDEN_HARDCODED_NAMES_RE = re.compile(r"极其猫|及其猫|暮暮|糖猫")


class TestReflectionAndLifecycle(unittest.TestCase):
    def test_prompt_lint_rules(self) -> None:
        for path in (
            REFLECTION_PROMPT_PATH,
            DRIFT_CHECK_PROMPT_PATH,
            PROACTIVE_PROMPT_PATH,
            VIDEO_WATCHER_PROMPT_PATH,
        ):
            raw = path.read_text(encoding="utf-8")
            self.assertIsNone(_FORBIDDEN_PSYCH_RE.search(raw), f"命中禁词: {path}")
            self.assertIsNone(_FORBIDDEN_SLASH_COMMENT_RE.search(raw), f"命中 // 注释: {path}")
            self.assertIsNone(_FORBIDDEN_JSON_BLOCK_RE.search(raw), f"命中 JSON 块: {path}")
            self.assertIsNone(
                _FORBIDDEN_HARDCODED_NAMES_RE.search(raw), f"命中硬编码角色名: {path}"
            )

    def test_strip_markdown_helper(self) -> None:
        self.assertEqual(
            strip_markdown("## 标题 **加粗** [链接](https://a.b) `code`"), "标题 加粗 链接 code"
        )

    def test_reflection_zero_token_skip_catchup_and_drift_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store: MemoryStore | None = None
            try:
                mgr = InstanceManager(FIXTURE_PERSONAS_DIR, root / "instances")
                sealed = mgr.seal(FIXTURE_PERSONA_ID, "synthetic_p3")
                store = MemoryStore(sealed.instance_dir / "memory.db")
                engine = StateEngine(
                    store.db,
                    knobs=sealed.preset.knobs,
                    cue_overrides=sealed.preset.cue_overrides,
                    rng=random.Random(7),
                )
                calls: list[dict[str, Any]] = []

                async def _mock_llm(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                    del prompt
                    calls.append(schema)
                    if schema == REFLECTION_SCHEMA:
                        return {
                            "owner_signal": "语气偏短，可能有点压着事",
                            "tomorrow_mood_shift": -2,
                            "diary": "今天大家挺安静的，感觉主人稍微有点累，明天轻声陪着吧。",
                            "tomorrow_hook": "顺便看看新发布的补丁",
                        }
                    if schema == DRIFT_CHECK_SCHEMA:
                        return {
                            "has_drift": True,
                            "drift_tag": "too_formal",
                            "drift_note": "近两天回复略偏书面，可适当松弛些。",
                        }
                    return {}

                svc = ReflectionService(
                    state_engine=engine,
                    timeline=store.timeline,
                    interests=store.interests,
                    preset=sealed.preset,
                    reflection_prompt_path=REFLECTION_PROMPT_PATH,
                    drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                    llm_caller=_mock_llm,
                )

                day1_03 = int(datetime(2026, 12, 20, 3, 15).timestamp())
                res_empty = asyncio.run(svc.run_daily_reflection(now_ts=day1_03))
                self.assertIsNone(res_empty)
                self.assertEqual(len(calls), 0)

                day2_09 = day1_03 + 30 * 3600
                store.timeline.add_event(
                    event_type="chat_highlight",
                    first_person_summary="群里聊了半天熬夜写代码",
                    sanitized_source_platform="qq",
                    timestamp=day2_09 - 3600,
                )
                self.assertTrue(should_run_reflection(day1_03, day2_09))
                res_run = asyncio.run(svc.run_daily_reflection(now_ts=day2_09))
                self.assertIsNotNone(res_run)
                assert res_run is not None
                self.assertEqual(res_run.tomorrow_mood_shift, -2)
                self.assertEqual(len(calls), 1)

                res_dup = asyncio.run(svc.run_daily_reflection(now_ts=day2_09 + 7200))
                self.assertIsNone(res_dup)
                self.assertEqual(len(calls), 1)

                st = engine.get_state()
                self.assertAlmostEqual(st.tomorrow_mood_bias, -10.0)
                self.assertEqual(st.owner_signal_note, "语气偏短，可能有点压着事")

                drift = asyncio.run(svc.run_weekly_drift_check(now_ts=day2_09 + 100))
                self.assertIsNotNone(drift)
                assert drift is not None
                self.assertTrue(drift.has_drift)
                self.assertEqual(drift.drift_tag, "too_formal")
                self.assertEqual(mgr.verify_snapshot("synthetic_p3").sha256, sealed.sha256)
            finally:
                if store is not None:
                    store.close()
                clear_readonly_tree(root)

    def test_drift_missing_fields_do_not_advance_waterline(self) -> None:
        with make_test_env(seed=7) as env:

            async def _missing_fields(_prompt: str, _schema: dict[str, Any]) -> dict[str, Any]:
                return {"has_drift": True}

            svc = ReflectionService(
                state_engine=env.engine,
                timeline=env.store.timeline,
                interests=env.store.interests,
                preset=env.preset,
                reflection_prompt_path=REFLECTION_PROMPT_PATH,
                drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                llm_caller=_missing_fields,
            )
            ts = int(datetime(2026, 12, 27, 12, 0).timestamp())
            env.store.timeline.add_event(
                event_type="daily_diary",
                first_person_summary="今天完成了一个小目标",
                sanitized_source_platform="internal",
                timestamp=ts - 3600,
            )
            before = env.engine.get_state().last_drift_check_ts
            self.assertIsNone(asyncio.run(svc.run_weekly_drift_check(now_ts=ts, force=True)))
            self.assertEqual(env.engine.get_state().last_drift_check_ts, before)

    def test_proactive_empty_pool_and_all_hard_gates_block(self) -> None:
        with make_test_env(seed=11) as env:

            async def _unused_llm(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                del prompt, schema
                raise AssertionError("hard gate should block before calling LLM")

            scheduler = LifecycleScheduler(
                state_engine=env.engine,
                timeline=env.store.timeline,
                preset=env.preset,
                prompt_path=PROACTIVE_PROMPT_PATH,
                llm_caller=_unused_llm,
                rng=random.Random(11),
            )
            now_day = int(datetime(2026, 12, 24, 15, 0).timestamp())
            good_caps = env.adapter.capabilities

            d_empty = asyncio.run(
                scheduler.evaluate_and_maybe_send(
                    adapter=env.adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=now_day - 3600,
                    now_ts=now_day,
                    local_hour=15,
                )
            )
            self.assertFalse(d_empty.sent)
            self.assertEqual(d_empty.blocked_reason, "empty_material_pool")
            self.assertFalse(d_empty.llm_called)

            for label, caps, last_chat, hour, energy, social, is_muted, expected_reason in [
                (
                    "no_proactive",
                    AdapterCapabilities(supports_proactive=False),
                    now_day - 600,
                    15,
                    80.0,
                    80.0,
                    False,
                    "adapter_no_proactive",
                ),
                (
                    "public",
                    AdapterCapabilities(supports_proactive=True, is_public_channel=True),
                    now_day - 600,
                    15,
                    80.0,
                    80.0,
                    False,
                    "public_channel_blocked",
                ),
                (
                    "window_expired",
                    good_caps,
                    now_day - 30 * 3600,
                    15,
                    80.0,
                    80.0,
                    False,
                    "proactive_window_expired",
                ),
                (
                    "session_muted",
                    good_caps,
                    now_day - 600,
                    15,
                    80.0,
                    80.0,
                    True,
                    "session_muted_blocked",
                ),
                (
                    "sleep_hour",
                    good_caps,
                    now_day - 600,
                    3,
                    80.0,
                    80.0,
                    False,
                    "sleep_hours_blocked",
                ),
                (
                    "low_energy",
                    good_caps,
                    now_day - 600,
                    15,
                    20.0,
                    80.0,
                    False,
                    "low_energy_blocked",
                ),
                (
                    "low_social",
                    good_caps,
                    now_day - 600,
                    15,
                    80.0,
                    20.0,
                    False,
                    "low_social_battery_blocked",
                ),
            ]:
                env.set_active_state(now_day, energy=energy, social_battery=social)
                ok, reason, _ = scheduler.check_hard_gates(
                    capabilities=caps,
                    now_ts=now_day,
                    last_chat_ts=last_chat,
                    local_hour=hour,
                    is_muted=is_muted,
                )
                self.assertFalse(ok, f"{label} 应被拦截")
                self.assertEqual(reason, expected_reason)

    def test_proactive_weak_hook_rejected_strong_strips_markdown_and_dedups(self) -> None:
        with make_test_env(seed=11) as env:
            llm_replies: list[dict[str, Any]] = []

            async def _mock_proactive_llm(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                del prompt
                self.assertEqual(schema, PROACTIVE_SCHEMA)
                return llm_replies.pop(0)

            scheduler = LifecycleScheduler(
                state_engine=env.engine,
                timeline=env.store.timeline,
                preset=env.preset,
                prompt_path=PROACTIVE_PROMPT_PATH,
                llm_caller=_mock_proactive_llm,
                rng=random.Random(11),
            )
            now_day = int(datetime(2026, 12, 24, 15, 0).timestamp())
            mat_id = env.store.timeline.add_event(
                event_type="watched_video",
                first_person_summary="看到个把星际公民飞船做成乐高的神人视频",
                sanitized_source_platform="bili",
                timestamp=now_day - 1800,
            )
            env.set_active_state(now_day)

            llm_replies.append(
                {
                    "hook_quality": "weak",
                    "should_send": True,
                    "message": "随便聊聊",
                    "material_id": str(mat_id),
                    "timeline_note": None,
                }
            )
            d_weak = asyncio.run(
                scheduler.evaluate_and_maybe_send(
                    adapter=env.adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=now_day - 3600,
                    now_ts=now_day,
                    local_hour=15,
                )
            )
            self.assertFalse(d_weak.sent)
            self.assertEqual(d_weak.blocked_reason, "hook_quality_not_strong")
            self.assertEqual(len(env.adapter.sent_messages), 0)

            later_ts = now_day + 12 * 3600
            env.set_active_state(later_ts)
            llm_replies.append(
                {
                    "hook_quality": "strong",
                    "should_send": True,
                    "message": "刚刷到个**乐高星际公民**太绝了，你要不要瞄一眼？",
                    "material_id": str(mat_id),
                    "timeline_note": "顺手分享了乐高飞船视频",
                }
            )
            d_sent = asyncio.run(
                scheduler.evaluate_and_maybe_send(
                    adapter=env.adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=later_ts - 3600,
                    now_ts=later_ts,
                    local_hour=16,
                )
            )
            self.assertTrue(d_sent.sent)
            self.assertEqual(d_sent.material_id, str(mat_id))
            self.assertEqual(len(env.adapter.sent_messages), 1)
            self.assertEqual(
                env.adapter.sent_messages[0][1], "刚刷到个乐高星际公民太绝了，你要不要瞄一眼？"
            )

            d_again = asyncio.run(
                scheduler.evaluate_and_maybe_send(
                    adapter=env.adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=later_ts - 3600,
                    now_ts=later_ts + 60,
                    local_hour=16,
                )
            )
            self.assertFalse(d_again.sent)
            self.assertEqual(d_again.blocked_reason, "cooldown_or_backoff")
            self.assertEqual(
                env.store.timeline.get_unshared_events(event_types=("watched_video",)), []
            )
            self.assertEqual(env.engine.get_state().consecutive_ignored, 1)
            scheduler.on_user_reply(later_ts + 120)
            self.assertEqual(env.engine.get_state().consecutive_ignored, 0)

    def test_interleaved_proactive_share_preserves_foreground_waterlines(self) -> None:
        with make_test_env(seed=19) as env:
            base_ts = int(datetime(2026, 12, 26, 15, 0).timestamp())
            st = env.engine.get_state()
            st.mood_slow = 65.0
            st.mood_fast = 0.0
            st.energy = 85.0
            st.social_battery = 85.0
            st.satiety = 80.0
            st.satiety_updated_at = base_ts
            st.last_active_ts = base_ts
            st.updated_at = base_ts
            env.engine.save_state(st)

            mat_id = env.store.timeline.add_event(
                event_type="chat_highlight",
                first_person_summary="下午聊到了新相机镜头",
                sanitized_source_platform="qq",
                timestamp=base_ts - 600,
            )
            fg_after_proactive: list[float] = []

            async def _interleaved_proactive_llm(
                prompt: str, schema: dict[str, Any]
            ) -> dict[str, Any]:
                del prompt
                self.assertEqual(schema, PROACTIVE_SCHEMA)
                fg = env.engine.observe_signal(
                    PhysicalSignal(
                        session_id="qq:group:100001",
                        user_id="qq:user:20001",
                        text="哈哈太棒了好耶！！！",
                        now_ts=base_ts + 30,
                        local_hour=15,
                        interest_hit_score=80.0,
                        is_reply_or_followup=True,
                        is_direct_call=True,
                    ),
                    engaged=True,
                )
                fg_after_proactive.extend([fg.mood_fast, fg.energy, float(fg.updated_at)])
                return {
                    "hook_quality": "strong",
                    "should_send": True,
                    "message": "刚才想到那个镜头评测挺有意思的",
                    "material_id": str(mat_id),
                    "timeline_note": "主动聊了镜头评测",
                }

            scheduler = LifecycleScheduler(
                state_engine=env.engine,
                timeline=env.store.timeline,
                preset=env.preset,
                prompt_path=PROACTIVE_PROMPT_PATH,
                llm_caller=_interleaved_proactive_llm,
                rng=random.Random(19),
            )
            dec = asyncio.run(
                scheduler.evaluate_and_maybe_send(
                    adapter=env.adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=base_ts - 1800,
                    now_ts=base_ts,
                    local_hour=15,
                )
            )
            self.assertTrue(dec.sent)
            after_proactive = env.engine.get_state()
            self.assertAlmostEqual(after_proactive.mood_fast, fg_after_proactive[0], places=9)
            self.assertAlmostEqual(after_proactive.energy, fg_after_proactive[1], places=9)
            self.assertEqual(after_proactive.updated_at, int(fg_after_proactive[2]))
            self.assertEqual(after_proactive.consecutive_ignored, 1)
            self.assertEqual(after_proactive.last_proactive_ts, base_ts)

            scheduler.on_user_reply(base_ts + 90)
            after_reply = env.engine.get_state()
            self.assertEqual(after_reply.consecutive_ignored, 0)
            self.assertAlmostEqual(after_reply.mood_fast, fg_after_proactive[0], places=9)
            self.assertEqual(after_reply.updated_at, int(fg_after_proactive[2]))

    def test_interleaved_reflection_and_drift_preserve_foreground_waterlines(self) -> None:
        with make_test_env(seed=19) as env:
            base_ts = int(datetime(2026, 12, 26, 15, 0).timestamp())
            env.set_active_state(base_ts)
            env.store.timeline.add_event(
                event_type="chat_highlight",
                first_person_summary="下午聊到了新相机镜头",
                sanitized_source_platform="qq",
                timestamp=base_ts - 600,
            )
            fg_after_reflection: list[float] = []

            async def _interleaved_reflection_llm(
                prompt: str, schema: dict[str, Any]
            ) -> dict[str, Any]:
                del prompt
                fg2 = env.engine.observe_signal(
                    PhysicalSignal(
                        session_id="qq:group:100001",
                        user_id="qq:user:20002",
                        text="难受破防好累",
                        now_ts=base_ts + 120,
                        local_hour=15,
                        burst_count=2,
                        is_direct_call=True,
                    ),
                    engaged=True,
                )
                fg_after_reflection[:] = [fg2.mood_fast, fg2.energy, float(fg2.updated_at)]
                if schema == REFLECTION_SCHEMA:
                    return {
                        "owner_signal": None,
                        "tomorrow_mood_shift": 1,
                        "diary": "今天聊了镜头评测，挺充实的。",
                        "tomorrow_hook": None,
                    }
                return {
                    "has_drift": False,
                    "drift_tag": "none",
                    "drift_note": None,
                }

            svc = ReflectionService(
                state_engine=env.engine,
                timeline=env.store.timeline,
                interests=env.store.interests,
                preset=env.preset,
                reflection_prompt_path=REFLECTION_PROMPT_PATH,
                drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                llm_caller=_interleaved_reflection_llm,
            )
            ref_ts = base_ts + 10 * 3600
            ref_res = asyncio.run(svc.run_daily_reflection(now_ts=ref_ts, force=True))
            self.assertIsNotNone(ref_res)
            after_ref = env.engine.get_state()
            self.assertAlmostEqual(after_ref.mood_fast, fg_after_reflection[0], places=9)
            self.assertAlmostEqual(after_ref.energy, fg_after_reflection[1], places=9)
            self.assertEqual(after_ref.updated_at, int(fg_after_reflection[2]))
            self.assertEqual(after_ref.last_reflection_ts, ref_ts)
            self.assertAlmostEqual(after_ref.tomorrow_mood_bias, 5.0, places=6)

            drift_ts = ref_ts + 60
            drift_res = asyncio.run(svc.run_weekly_drift_check(now_ts=drift_ts, force=True))
            self.assertIsNotNone(drift_res)
            after_drift = env.engine.get_state()
            self.assertAlmostEqual(after_drift.mood_fast, fg_after_reflection[0], places=9)
            self.assertAlmostEqual(after_drift.energy, fg_after_reflection[1], places=9)
            self.assertEqual(after_drift.updated_at, int(fg_after_reflection[2]))
            self.assertEqual(after_drift.last_drift_check_ts, drift_ts)

    def test_proactive_share_send_failure_does_not_dirty_state_and_allows_retry(self) -> None:
        base_ts = int(datetime(2026, 12, 26, 14, 0).timestamp())
        with make_test_env(
            seed=23,
            send_outcomes=[None, "", RuntimeError("gateway_disconnected"), "msg-ok-1"],
        ) as env:
            mat_id = env.store.timeline.add_event(
                event_type="chat_highlight",
                first_person_summary="聊到了星际公民新飞船涂装",
                sanitized_source_platform="qq",
                timestamp=base_ts - 600,
            )

            async def _strong_llm(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                del prompt
                self.assertEqual(schema, PROACTIVE_SCHEMA)
                return {
                    "hook_quality": "strong",
                    "should_send": True,
                    "message": "刚才看到新飞船涂装实拍，感觉你会喜欢喵~",
                    "material_id": str(mat_id),
                    "timeline_note": "主动分享了飞船涂装",
                }

            scheduler = LifecycleScheduler(
                state_engine=env.engine,
                timeline=env.store.timeline,
                preset=env.preset,
                prompt_path=PROACTIVE_PROMPT_PATH,
                llm_caller=_strong_llm,
                rng=random.Random(23),
            )

            for attempt_ts, expected_reason in [
                (base_ts, "send_failed"),
                (base_ts + 3700, "send_failed"),
                (base_ts + 7400, "send_error"),
            ]:
                env.set_active_state(attempt_ts)
                dec = asyncio.run(
                    scheduler.evaluate_and_maybe_send(
                        adapter=env.adapter,
                        target_session_id="qq:dm:10001",
                        last_chat_ts=attempt_ts - 1800,
                        now_ts=attempt_ts,
                        local_hour=15,
                    )
                )
                self.assertFalse(dec.sent)
                self.assertEqual(dec.blocked_reason, expected_reason)
                self.assertEqual(dec.material_id, str(mat_id))
                self.assertEqual(env.engine.get_state().consecutive_ignored, 0)
                unshared = env.store.timeline.get_unshared_events(event_types=("chat_highlight",))
                self.assertEqual([ev.id for ev in unshared], [mat_id])
                proactive_events = env.store.timeline.get_events_between(
                    0,
                    attempt_ts + 10,
                    event_types=("proactive_share",),
                )
                self.assertEqual(proactive_events, [])

            retry_ts = base_ts + 11100
            env.set_active_state(retry_ts)
            dec_ok = asyncio.run(
                scheduler.evaluate_and_maybe_send(
                    adapter=env.adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=retry_ts - 1800,
                    now_ts=retry_ts,
                    local_hour=16,
                )
            )
            self.assertTrue(dec_ok.sent)
            self.assertEqual(dec_ok.material_id, str(mat_id))
            self.assertEqual(len(env.adapter.sent_messages), 4)
            self.assertEqual(env.engine.get_state().consecutive_ignored, 1)
            self.assertEqual(
                env.store.timeline.get_unshared_events(event_types=("chat_highlight",)),
                [],
            )
            proactive_events = env.store.timeline.get_events_between(
                0,
                retry_ts + 10,
                event_types=("proactive_share",),
            )
            self.assertEqual(len(proactive_events), 1)

    def test_proactive_outbound_intent_retries_explicit_failures_and_marks_sent(self) -> None:
        base_ts = int(datetime(2026, 12, 30, 15, 0).timestamp())
        with make_test_env(
            seed=17,
            send_outcomes=[RuntimeError("gateway_down"), None, "qq-msg-777"],
        ) as env:
            mat_retry = env.store.timeline.add_event(
                event_type="chat_highlight",
                first_person_summary="群友刚分享了超帅的机械键盘轴体测评",
                sanitized_source_platform="qq",
                timestamp=base_ts - 600,
            )

            async def fake_llm(_prompt: str, _schema: dict[str, Any]) -> dict[str, Any]:
                return {
                    "hook_quality": "strong",
                    "should_send": True,
                    "message": "刚才看到一个超有意思的键盘测评",
                    "material_id": str(mat_retry),
                    "timeline_note": "主动分享了键盘测评",
                }

            scheduler = LifecycleScheduler(
                state_engine=env.engine,
                timeline=env.store.timeline,
                preset=env.preset,
                prompt_path=PROACTIVE_PROMPT_PATH,
                llm_caller=fake_llm,
                rng=random.Random(17),
                runtime_state_repo=env.store.runtime_state,
            )

            for idx, (attempt_ts, expected_reason) in enumerate(
                [(base_ts, "send_error"), (base_ts + 3700, "send_failed")],
                start=1,
            ):
                env.set_active_state(attempt_ts)
                dec = asyncio.run(
                    scheduler.evaluate_and_maybe_send(
                        adapter=env.adapter,
                        target_session_id="qq:dm:10001",
                        last_chat_ts=attempt_ts - 600,
                        now_ts=attempt_ts,
                        local_hour=15,
                    )
                )
                self.assertFalse(dec.sent)
                self.assertEqual(dec.blocked_reason, expected_reason)
                intent = env.store.runtime_state.get_outbound_intent(
                    f"proactive:mat:{mat_retry}:try:{idx}"
                )
                assert intent is not None
                self.assertEqual(intent.status, OutboundIntentStatus.FAILED)

            ok_ts = base_ts + 7400
            env.set_active_state(ok_ts)
            dec_ok = asyncio.run(
                scheduler.evaluate_and_maybe_send(
                    adapter=env.adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=ok_ts - 600,
                    now_ts=ok_ts,
                    local_hour=16,
                )
            )
            self.assertTrue(dec_ok.sent)
            sent_intent = env.store.runtime_state.get_outbound_intent(
                f"proactive:mat:{mat_retry}:try:3"
            )
            assert sent_intent is not None
            self.assertEqual(sent_intent.status, OutboundIntentStatus.SENT)
            self.assertEqual(sent_intent.external_ref, "qq-msg-777")

    def test_proactive_outbound_intent_aborts_crash_pending_without_affecting_bili(self) -> None:
        ok_ts = int(datetime(2026, 12, 30, 17, 0).timestamp())
        with make_test_env(seed=19) as env:
            mat_crash = env.store.timeline.add_event(
                event_type="chat_highlight",
                first_person_summary="刚看到一场很精彩的游戏比赛",
                sanitized_source_platform="qq",
                timestamp=ok_ts + 100,
            )
            crash_key = f"proactive:mat:{mat_crash}:try:1"
            self.assertTrue(
                env.store.runtime_state.claim_outbound_intent(
                    intent_key=crash_key,
                    platform="qq",
                    session_id="qq:dm:10001",
                    now_ts=ok_ts + 200,
                ).claimed
            )
            self.assertTrue(
                env.store.runtime_state.claim_outbound_intent(
                    intent_key="bili:approval:99",
                    platform="bilibili",
                    session_id="bilibili:thread:opaque_99",
                    now_ts=ok_ts + 200,
                ).claimed
            )

            llm_calls = 0

            async def counting_llm(_prompt: str, _schema: dict[str, Any]) -> dict[str, Any]:
                nonlocal llm_calls
                llm_calls += 1
                return {
                    "hook_quality": "strong",
                    "should_send": True,
                    "message": "不应被重发",
                    "material_id": str(mat_crash),
                }

            restarted = LifecycleScheduler(
                state_engine=env.engine,
                timeline=env.store.timeline,
                preset=env.preset,
                prompt_path=PROACTIVE_PROMPT_PATH,
                llm_caller=counting_llm,
                rng=random.Random(19),
                runtime_state_repo=env.store.runtime_state,
            )
            aborted_intent = env.store.runtime_state.get_outbound_intent(crash_key)
            assert aborted_intent is not None
            self.assertEqual(aborted_intent.status, OutboundIntentStatus.ABORTED)
            self.assertEqual(aborted_intent.error_category, "crash_uncertain")

            bili_still_pending = env.store.runtime_state.get_outbound_intent("bili:approval:99")
            assert bili_still_pending is not None
            self.assertEqual(bili_still_pending.status, OutboundIntentStatus.PENDING)

            after_restart_ts = ok_ts + 4000
            env.set_active_state(after_restart_ts)
            sent_before = len(env.adapter.sent_messages)
            dec_after = asyncio.run(
                restarted.evaluate_and_maybe_send(
                    adapter=env.adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=after_restart_ts - 600,
                    now_ts=after_restart_ts,
                    local_hour=17,
                )
            )
            self.assertFalse(dec_after.sent)
            self.assertEqual(dec_after.blocked_reason, "empty_material_pool")
            self.assertFalse(dec_after.llm_called)
            self.assertEqual(llm_calls, 0)
            self.assertEqual(len(env.adapter.sent_messages), sent_before)

    def test_reflection_hook_deterministic_writes_zero_dirty_on_errors_and_silent_degradation(
        self,
    ) -> None:
        with make_test_env(seed=37) as env:
            base_ts = int(datetime(2026, 12, 28, 3, 30).timestamp())
            owner_dm = "qq:dm:10001"
            owner_uid = "qq:user:10001"

            def _living_counts() -> tuple[int, int, int]:
                c_row = env.store.db.conn.execute(
                    "SELECT COUNT(*) FROM memory_candidates"
                ).fetchone()
                n_row = env.store.db.conn.execute(
                    "SELECT COUNT(*) FROM prospective_notes"
                ).fetchone()
                d_row = env.store.db.conn.execute("SELECT COUNT(*) FROM deep_memories").fetchone()
                assert c_row is not None and n_row is not None and d_row is not None
                return int(c_row[0]), int(n_row[0]), int(d_row[0])

            # 1. Zero events -> 0-token skip, zero living writes
            async def _never_called(_p: str, _s: dict[str, Any]) -> dict[str, Any]:
                raise AssertionError("should skip without LLM call")

            skip_svc = ReflectionService(
                state_engine=env.engine,
                timeline=env.store.timeline,
                interests=env.store.interests,
                preset=env.preset,
                reflection_prompt_path=REFLECTION_PROMPT_PATH,
                drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                llm_caller=_never_called,
                living_repo=env.store.living,
                owner_dm_session_id=owner_dm,
                owner_user_id=owner_uid,
            )
            self.assertIsNone(asyncio.run(skip_svc.run_daily_reflection(now_ts=base_ts)))
            self.assertEqual(_living_counts(), (0, 0, 0))

            # Seed one timeline event for subsequent reflection runs
            day2_ts = base_ts + 86400
            env.store.timeline.add_event(
                event_type="chat_highlight",
                first_person_summary="聊到了新项目上线安排",
                sanitized_source_platform="qq",
                timestamp=day2_ts - 1800,
            )

            # 2. LLM exception -> zero dirty writes
            async def _boom_llm(_p: str, _s: dict[str, Any]) -> dict[str, Any]:
                raise RuntimeError("synthetic reflection failure")

            err_svc = ReflectionService(
                state_engine=env.engine,
                timeline=env.store.timeline,
                interests=env.store.interests,
                preset=env.preset,
                reflection_prompt_path=REFLECTION_PROMPT_PATH,
                drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                llm_caller=_boom_llm,
                error_cooldown_seconds=0,
                living_repo=env.store.living,
                owner_dm_session_id=owner_dm,
                owner_user_id=owner_uid,
            )
            self.assertIsNone(asyncio.run(err_svc.run_daily_reflection(now_ts=day2_ts, force=True)))
            self.assertEqual(_living_counts(), (0, 0, 0))

            # 3. Invalid JSON / schema payloads -> zero dirty writes
            bad_payloads: list[Any] = [
                None,
                "not-a-dict",
                {"diary": "缺少 mood_shift"},
                {"tomorrow_mood_shift": 9, "diary": "mood_shift 越界"},
                {"tomorrow_mood_shift": True, "diary": "mood_shift 布尔"},
                {"tomorrow_mood_shift": 0, "diary": "   "},
                {"tomorrow_mood_shift": 0, "diary": "合法日记", "tomorrow_hook": 12345},
            ]
            for idx, payload in enumerate(bad_payloads):

                async def _bad_llm(_p: str, _s: dict[str, Any], out: Any = payload) -> Any:
                    return out

                bad_svc = ReflectionService(
                    state_engine=env.engine,
                    timeline=env.store.timeline,
                    interests=env.store.interests,
                    preset=env.preset,
                    reflection_prompt_path=REFLECTION_PROMPT_PATH,
                    drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                    llm_caller=_bad_llm,
                    error_cooldown_seconds=0,
                    living_repo=env.store.living,
                    owner_dm_session_id=owner_dm,
                    owner_user_id=owner_uid,
                )
                self.assertIsNone(
                    asyncio.run(bad_svc.run_daily_reflection(now_ts=day2_ts + idx, force=True))
                )
            self.assertEqual(_living_counts(), (0, 0, 0))
            self.assertEqual(
                env.store.timeline.get_events_between(
                    0, day2_ts + 100, event_types=("daily_diary",)
                ),
                [],
            )

            # 4. Dual gate blocks non-DM and public sessions with zero writes
            for blocked_sid in ("qq:group:100001", "bilibili:dm:10001", "bilibili:thread:pub01"):
                outcome = persist_reflection_hook_memory(
                    "明天记得提醒主人提交发布清单",
                    living_repo=env.store.living,
                    owner_dm_session_id=blocked_sid,
                    owner_user_id=owner_uid,
                    now_ts=day2_ts,
                )
                self.assertEqual(outcome.kind, "skipped")
                self.assertIsNone(outcome.record_id)
            self.assertEqual(_living_counts(), (0, 0, 0))

            # 5. Valid reflection with followup hook -> 1 prospective note (TTL 3d)
            async def _followup_llm(_p: str, _s: dict[str, Any]) -> dict[str, Any]:
                return {
                    "owner_signal": None,
                    "tomorrow_mood_shift": 1,
                    "diary": "今天大家干劲很足。",
                    "tomorrow_hook": "明天顺便提醒主人提交发布清单",
                }

            ok_svc = ReflectionService(
                state_engine=env.engine,
                timeline=env.store.timeline,
                interests=env.store.interests,
                preset=env.preset,
                reflection_prompt_path=REFLECTION_PROMPT_PATH,
                drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                llm_caller=_followup_llm,
                living_repo=env.store.living,
                owner_dm_session_id=owner_dm,
                owner_user_id=owner_uid,
            )
            res_note = asyncio.run(ok_svc.run_daily_reflection(now_ts=day2_ts, force=True))
            self.assertIsNotNone(res_note)
            self.assertEqual(_living_counts(), (0, 1, 0))
            active_notes = env.store.living.get_active_prospective_notes(owner_dm, now_ts=day2_ts)
            self.assertEqual(len(active_notes), 1)
            self.assertEqual(active_notes[0].expires_at, day2_ts + 3 * 86400)

            # 6. Valid reflection with factual hook -> 1 summary candidate (<=0.70, not promoted)
            day3_ts = day2_ts + 86400
            env.store.timeline.add_event(
                event_type="chat_highlight",
                first_person_summary="今天聊了新入手的咖啡豆",
                sanitized_source_platform="qq",
                timestamp=day3_ts - 600,
            )

            async def _summary_cand_llm(_p: str, _s: dict[str, Any]) -> dict[str, Any]:
                return {
                    "owner_signal": None,
                    "tomorrow_mood_shift": 0,
                    "diary": "今天话题很轻松。",
                    "tomorrow_hook": "主人最近迷上了浅烘手冲咖啡豆",
                }

            cand_svc = ReflectionService(
                state_engine=env.engine,
                timeline=env.store.timeline,
                interests=env.store.interests,
                preset=env.preset,
                reflection_prompt_path=REFLECTION_PROMPT_PATH,
                drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                llm_caller=_summary_cand_llm,
                living_repo=env.store.living,
                owner_dm_session_id=owner_dm,
                owner_user_id=owner_uid,
            )
            res_cand = asyncio.run(cand_svc.run_daily_reflection(now_ts=day3_ts, force=True))
            self.assertIsNotNone(res_cand)
            self.assertEqual(_living_counts(), (1, 1, 0))
            pending = env.store.living.list_pending_candidates(limit=10, now_ts=day3_ts)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0].session_id, owner_dm)
            self.assertLessEqual(pending[0].confidence, 0.70)
            self.assertIs(
                env.store.living.get_candidate_meta(pending[0].id).source_kind,
                CandidateSourceKind.SUMMARY,
            )

            # 7. Living repo error during hook persistence silently degrades without breaking reflection
            day4_ts = day3_ts + 86400
            env.store.timeline.add_event(
                event_type="chat_highlight",
                first_person_summary="今天讨论了版本验收",
                sanitized_source_platform="qq",
                timestamp=day4_ts - 600,
            )
            with patch.object(
                env.store.living,
                "add_prospective_note",
                side_effect=RuntimeError("synthetic note store failure"),
            ):
                res_degraded = asyncio.run(ok_svc.run_daily_reflection(now_ts=day4_ts, force=True))
            self.assertIsNotNone(res_degraded)
            assert res_degraded is not None
            self.assertGreater(res_degraded.timeline_event_id, 0)

    def test_reflection_hook_merge_preserves_conflict_metadata_across_source_tiers(self) -> None:
        with make_test_env(seed=39) as env:
            base_ts = int(datetime(2026, 12, 29, 3, 30).timestamp())
            owner_dm = "qq:dm:10001"
            owner_uid = "qq:user:10001"

            # 1. Existing EXTERNAL_MEDIA (0.55) candidate with POTENTIAL_CONFLICT:
            #    merging reflection SUMMARY upgrades source to SUMMARY (0.70) while preserving conflict metadata
            ext_text = "主人最近迷上了浅烘手冲咖啡豆"
            ext_cid = env.store.living.upsert_memory_candidate(
                owner_dm,
                ext_text,
                subject_user_id=owner_uid,
                category="fact",
                confidence=0.52,
                now_ts=base_ts - 3600,
            )
            assert ext_cid is not None
            self.assertTrue(
                env.store.living.save_candidate_meta(
                    ext_cid,
                    make_candidate_meta(
                        CandidateSourceKind.EXTERNAL_MEDIA,
                        conflict_status=CandidateConflictStatus.POTENTIAL_CONFLICT,
                        conflict_target_ids=(11, 12),
                    ),
                    now_ts=base_ts - 3600,
                )
            )

            out_ext = persist_reflection_hook_memory(
                ext_text,
                living_repo=env.store.living,
                owner_dm_session_id=owner_dm,
                owner_user_id=owner_uid,
                now_ts=base_ts,
            )
            self.assertEqual(out_ext.kind, "summary_candidate")
            self.assertEqual(out_ext.record_id, ext_cid)
            merged_ext_meta = env.store.living.get_candidate_meta(ext_cid)
            self.assertIs(merged_ext_meta.source_kind, CandidateSourceKind.SUMMARY)
            self.assertAlmostEqual(merged_ext_meta.confidence_cap, 0.70, places=4)
            self.assertIs(
                merged_ext_meta.conflict_status,
                CandidateConflictStatus.POTENTIAL_CONFLICT,
            )
            self.assertEqual(merged_ext_meta.conflict_target_ids, (11, 12))

            # 2. Existing SUMMARY (0.70) candidate with SUPERSEDED:
            #    merging reflection SUMMARY preserves SUPERSEDED and conflict_target_ids
            sum_text = "主人最近换了静音机械键盘轴体"
            sum_cid = env.store.living.upsert_memory_candidate(
                owner_dm,
                sum_text,
                subject_user_id=owner_uid,
                category="fact",
                confidence=0.65,
                now_ts=base_ts - 3600,
            )
            assert sum_cid is not None
            self.assertTrue(
                env.store.living.save_candidate_meta(
                    sum_cid,
                    make_candidate_meta(
                        CandidateSourceKind.SUMMARY,
                        conflict_status=CandidateConflictStatus.SUPERSEDED,
                        conflict_target_ids=(21,),
                    ),
                    now_ts=base_ts - 3600,
                )
            )
            out_sum = persist_reflection_hook_memory(
                sum_text,
                living_repo=env.store.living,
                owner_dm_session_id=owner_dm,
                owner_user_id=owner_uid,
                now_ts=base_ts,
            )
            self.assertEqual(out_sum.kind, "summary_candidate")
            self.assertEqual(out_sum.record_id, sum_cid)
            merged_sum_meta = env.store.living.get_candidate_meta(sum_cid)
            self.assertIs(merged_sum_meta.source_kind, CandidateSourceKind.SUMMARY)
            self.assertAlmostEqual(merged_sum_meta.confidence_cap, 0.70, places=4)
            self.assertIs(merged_sum_meta.conflict_status, CandidateConflictStatus.SUPERSEDED)
            self.assertEqual(merged_sum_meta.conflict_target_ids, (21,))

            # 3. Existing USER_EXPLICIT (0.85) candidate with POTENTIAL_CONFLICT:
            #    merging reflection SUMMARY preserves USER_EXPLICIT (0.85) AND conflict metadata
            exp_text = "主人最近搬进了带阳台的书房"
            exp_cid = env.store.living.upsert_memory_candidate(
                owner_dm,
                exp_text,
                subject_user_id=owner_uid,
                category="fact",
                confidence=0.80,
                now_ts=base_ts - 3600,
            )
            assert exp_cid is not None
            self.assertTrue(
                env.store.living.save_candidate_meta(
                    exp_cid,
                    make_candidate_meta(
                        CandidateSourceKind.USER_EXPLICIT,
                        conflict_status=CandidateConflictStatus.POTENTIAL_CONFLICT,
                        conflict_target_ids=(33,),
                    ),
                    now_ts=base_ts - 3600,
                )
            )
            out_exp = persist_reflection_hook_memory(
                exp_text,
                living_repo=env.store.living,
                owner_dm_session_id=owner_dm,
                owner_user_id=owner_uid,
                now_ts=base_ts,
            )
            self.assertEqual(out_exp.kind, "summary_candidate")
            self.assertEqual(out_exp.record_id, exp_cid)
            merged_exp_meta = env.store.living.get_candidate_meta(exp_cid)
            self.assertIs(merged_exp_meta.source_kind, CandidateSourceKind.USER_EXPLICIT)
            self.assertAlmostEqual(merged_exp_meta.confidence_cap, 0.85, places=4)
            self.assertIs(
                merged_exp_meta.conflict_status,
                CandidateConflictStatus.POTENTIAL_CONFLICT,
            )
            self.assertEqual(merged_exp_meta.conflict_target_ids, (33,))


if __name__ == "__main__":
    unittest.main()
