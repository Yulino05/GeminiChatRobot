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

from core.config import (
    DRIFT_CHECK_PROMPT_PATH,
    PROACTIVE_PROMPT_PATH,
    REFLECTION_PROMPT_PATH,
    VIDEO_WATCHER_PROMPT_PATH,
)
from core.identifiers import ExternalMessageId, ExternalMessageIdInput
from core.memory import MemoryStore
from core.persona import (
    DRIFT_CHECK_SCHEMA,
    PROACTIVE_SCHEMA,
    REFLECTION_SCHEMA,
    InstanceManager,
    LifecycleScheduler,
    ReflectionService,
    StateEngine,
    should_run_reflection,
    strip_markdown,
)
from core.protocol import AdapterCapabilities, PlatformAdapter
from tests.support import (
    FIXTURE_PERSONA_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    preview_fixture_persona,
)

_FORBIDDEN_PSYCH_RE = re.compile(r"本我|自我|超我|\b(?:Id|Ego|Superego)\b")
_FORBIDDEN_SLASH_COMMENT_RE = re.compile(r"(?m)(?:^|\s)//")
_FORBIDDEN_JSON_BLOCK_RE = re.compile(r"```\s*json\b", re.IGNORECASE)
_FORBIDDEN_HARDCODED_NAMES_RE = re.compile(r"极其猫|及其猫|暮暮|糖猫")


class _StubAdapter(PlatformAdapter):
    platform_name = "qq"

    def __init__(self, caps: AdapterCapabilities) -> None:
        self.capabilities = caps
        self.sent_messages: list[tuple[str, str, bool]] = []

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        self.sent_messages.append((target_id, text, is_private))
        return str(len(self.sent_messages))


class TestReflectionAndLifecycle(unittest.TestCase):
    def test_phase3_4_6_prompt_lint_rules(self) -> None:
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

    def test_phase3_reflection_zero_token_skip_catchup_and_drift_check(self) -> None:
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
                calls: list[dict] = []

                async def _mock_llm(prompt: str, schema: dict) -> dict:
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
                # 1. 零事件零摘要当日 -> 0 次 LLM 调用
                res_empty = asyncio.run(svc.run_daily_reflection(now_ts=day1_03))
                self.assertIsNone(res_empty)
                self.assertEqual(len(calls), 0)

                # 2. 离线 30 小时后有新事件 -> 仅补跑一次，同日不重复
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
                self.assertEqual(res_run.tomorrow_mood_shift, -2)
                self.assertEqual(len(calls), 1)

                # 同一自然日再次调用不重复写日记
                res_dup = asyncio.run(svc.run_daily_reflection(now_ts=day2_09 + 7200))
                self.assertIsNone(res_dup)
                self.assertEqual(len(calls), 1)

                # 验证次日水位限幅校准与 P6 低落线索写入
                st = engine.get_state()
                self.assertAlmostEqual(st.tomorrow_mood_bias, -10.0)
                self.assertEqual(st.owner_signal_note, "语气偏短，可能有点压着事")

                # 3. 独立周度漂移检查写入 drift_note，且 id_snapshot.md 指纹毫发无损
                drift = asyncio.run(svc.run_weekly_drift_check(now_ts=day2_09 + 100))
                self.assertIsNotNone(drift)
                self.assertTrue(drift.has_drift)
                self.assertEqual(drift.drift_tag, "too_formal")
                self.assertEqual(mgr.verify_snapshot("synthetic_p3").sha256, sealed.sha256)
            finally:
                if store is not None:
                    store.close()
                clear_readonly_tree(root)

    def test_phase0a_drift_missing_fields_do_not_advance_waterline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store: MemoryStore | None = None
            try:
                mgr = InstanceManager(FIXTURE_PERSONAS_DIR, root / "instances")
                sealed = mgr.seal(FIXTURE_PERSONA_ID, "synthetic_p0a")
                store = MemoryStore(sealed.instance_dir / "memory.db")
                engine = StateEngine(
                    store.db,
                    knobs=sealed.preset.knobs,
                    cue_overrides=sealed.preset.cue_overrides,
                    rng=random.Random(7),
                )

                async def _missing_fields(_prompt: str, _schema: dict) -> dict:
                    return {"has_drift": True}

                svc = ReflectionService(
                    state_engine=engine,
                    timeline=store.timeline,
                    interests=store.interests,
                    preset=sealed.preset,
                    reflection_prompt_path=REFLECTION_PROMPT_PATH,
                    drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                    llm_caller=_missing_fields,
                )
                ts = int(datetime(2026, 12, 27, 12, 0).timestamp())
                store.timeline.add_event(
                    event_type="daily_diary",
                    first_person_summary="今天完成了一个小目标",
                    sanitized_source_platform="internal",
                    timestamp=ts - 3600,
                )
                before = engine.get_state().last_drift_check_ts
                self.assertIsNone(asyncio.run(svc.run_weekly_drift_check(now_ts=ts, force=True)))
                self.assertEqual(engine.get_state().last_drift_check_ts, before)
            finally:
                if store is not None:
                    store.close()
                clear_readonly_tree(root)

    def test_phase4_proactive_hard_gates_double_check_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            preset = preview_fixture_persona(Path(td) / "instances")
            store = MemoryStore(Path(td) / "memory.db")
            try:
                engine = StateEngine(
                    store.db,
                    knobs=preset.knobs,
                    cue_overrides=preset.cue_overrides,
                    rng=random.Random(11),
                )
                llm_replies: list[dict] = []

                async def _mock_proactive_llm(prompt: str, schema: dict) -> dict:
                    self.assertEqual(schema, PROACTIVE_SCHEMA)
                    return llm_replies.pop(0)

                scheduler = LifecycleScheduler(
                    state_engine=engine,
                    timeline=store.timeline,
                    preset=preset,
                    prompt_path=PROACTIVE_PROMPT_PATH,
                    llm_caller=_mock_proactive_llm,
                    rng=random.Random(11),
                )

                now_day = int(datetime(2026, 12, 24, 15, 0).timestamp())
                good_caps = AdapterCapabilities(
                    supports_proactive=True,
                    proactive_window_hours=24,
                    supports_markdown=False,
                    is_public_channel=False,
                )
                adapter = _StubAdapter(good_caps)

                # 1. 空素材池 -> 0 Token 拦截
                d_empty = asyncio.run(
                    scheduler.evaluate_and_maybe_send(
                        adapter=adapter,
                        target_session_id="qq:dm:10001",
                        last_chat_ts=now_day - 3600,
                        now_ts=now_day,
                        local_hour=15,
                    )
                )
                self.assertFalse(d_empty.sent)
                self.assertEqual(d_empty.blocked_reason, "empty_material_pool")
                self.assertFalse(d_empty.llm_called)

                # 添加一条未分享素材
                mat_id = store.timeline.add_event(
                    event_type="watched_video",
                    first_person_summary="看到个把星际公民飞船做成乐高的神人视频",
                    sanitized_source_platform="bili",
                    timestamp=now_day - 1800,
                )

                # 2. 禁推通道 / 公开渠道 / 超时窗口 / 静音与休眠时段 / 低社交电量 / 低精力 均拦截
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
                    st = engine.get_state()
                    st.energy = energy
                    st.social_battery = social
                    st.activity_mode = "活跃"
                    st.last_active_ts = now_day
                    engine.save_state(st)
                    ok, reason, _ = scheduler.check_hard_gates(
                        capabilities=caps,
                        now_ts=now_day,
                        last_chat_ts=last_chat,
                        local_hour=hour,
                        is_muted=is_muted,
                    )
                    self.assertFalse(ok, f"{label} 应被拦截")
                    self.assertEqual(reason, expected_reason)

                # 恢复健康水位
                st = engine.get_state()
                st.energy = 85.0
                st.social_battery = 85.0
                st.activity_mode = "活跃"
                st.last_active_ts = now_day
                engine.save_state(st)

                # 3. hook_quality="weak" 但 should_send=True -> 代码层强拦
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
                        adapter=adapter,
                        target_session_id="qq:dm:10001",
                        last_chat_ts=now_day - 3600,
                        now_ts=now_day,
                        local_hour=15,
                    )
                )
                self.assertFalse(d_weak.sent)
                self.assertEqual(d_weak.blocked_reason, "hook_quality_not_strong")
                self.assertEqual(len(adapter.sent_messages), 0)

                # 4. 12 小时后恢复 -> strong 且剥离 Markdown 发送成功，且同素材不再重发
                later_ts = now_day + 12 * 3600
                st = engine.get_state()
                st.satiety = 80.0
                st.satiety_updated_at = later_ts
                engine.save_state(st)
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
                        adapter=adapter,
                        target_session_id="qq:dm:10001",
                        last_chat_ts=later_ts - 3600,
                        now_ts=later_ts,
                        local_hour=16,
                    )
                )
                self.assertTrue(d_sent.sent)
                self.assertEqual(d_sent.material_id, str(mat_id))
                self.assertEqual(len(adapter.sent_messages), 1)
                self.assertEqual(
                    adapter.sent_messages[0][1], "刚刷到个乐高星际公民太绝了，你要不要瞄一眼？"
                )

                # 离线恢复单次评估后，立刻再评估被冷却拦截
                d_again = asyncio.run(
                    scheduler.evaluate_and_maybe_send(
                        adapter=adapter,
                        target_session_id="qq:dm:10001",
                        last_chat_ts=later_ts - 3600,
                        now_ts=later_ts + 60,
                        local_hour=16,
                    )
                )
                self.assertFalse(d_again.sent)
                self.assertEqual(d_again.blocked_reason, "cooldown_or_backoff")

                # 素材已被标记分享，即使冷却过后池子也已空不会重发同一素材
                self.assertEqual(
                    store.timeline.get_unshared_events(event_types=("watched_video",)), []
                )
                self.assertEqual(engine.get_state().consecutive_ignored, 1)
                scheduler.on_user_reply(later_ts + 120)
                self.assertEqual(engine.get_state().consecutive_ignored, 0)
            finally:
                store.close()

    def test_strip_markdown_helper(self) -> None:
        self.assertEqual(
            strip_markdown("## 标题 **加粗** [链接](https://a.b) `code`"), "标题 加粗 链接 code"
        )

    def test_interleaved_lifecycle_and_reflection_preserve_foreground_waterlines(self) -> None:
        from core.persona.state_math import PhysicalSignal

        with tempfile.TemporaryDirectory() as td:
            preset = preview_fixture_persona(Path(td) / "instances")
            store = MemoryStore(Path(td) / "memory.db")
            try:
                engine = StateEngine(
                    store.db,
                    knobs=preset.knobs,
                    cue_overrides=preset.cue_overrides,
                    rng=random.Random(19),
                )
                base_ts = int(datetime(2026, 12, 26, 15, 0).timestamp())
                st = engine.get_state()
                st.mood_slow = 65.0
                st.mood_fast = 0.0
                st.energy = 85.0
                st.social_battery = 85.0
                st.satiety = 80.0
                st.satiety_updated_at = base_ts
                st.last_active_ts = base_ts
                st.updated_at = base_ts
                engine.save_state(st)

                mat_id = store.timeline.add_event(
                    event_type="chat_highlight",
                    first_person_summary="下午聊到了新相机镜头",
                    sanitized_source_platform="qq",
                    timestamp=base_ts - 600,
                )

                fg_after_proactive: list[float] = []

                async def _interleaved_proactive_llm(prompt: str, schema: dict) -> dict:
                    del prompt
                    self.assertEqual(schema, PROACTIVE_SCHEMA)
                    # 在后台 LLM 等待返回期间，前台收到消息并写入快情绪与能耗
                    fg = engine.observe_signal(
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
                    state_engine=engine,
                    timeline=store.timeline,
                    preset=preset,
                    prompt_path=PROACTIVE_PROMPT_PATH,
                    llm_caller=_interleaved_proactive_llm,
                    rng=random.Random(19),
                )
                adapter = _StubAdapter(
                    AdapterCapabilities(
                        supports_proactive=True,
                        proactive_window_hours=24,
                        supports_markdown=False,
                        is_public_channel=False,
                    )
                )

                dec = asyncio.run(
                    scheduler.evaluate_and_maybe_send(
                        adapter=adapter,
                        target_session_id="qq:dm:10001",
                        last_chat_ts=base_ts - 1800,
                        now_ts=base_ts,
                        local_hour=15,
                    )
                )
                self.assertTrue(dec.sent)
                after_proactive = engine.get_state()
                self.assertAlmostEqual(after_proactive.mood_fast, fg_after_proactive[0], places=9)
                self.assertAlmostEqual(after_proactive.energy, fg_after_proactive[1], places=9)
                self.assertEqual(after_proactive.updated_at, int(fg_after_proactive[2]))
                self.assertEqual(after_proactive.consecutive_ignored, 1)
                self.assertEqual(after_proactive.last_proactive_ts, base_ts)

                # 用户回复触发 on_user_reply 清零 consecutive_ignored，仍不改动数值水位与 updated_at
                scheduler.on_user_reply(base_ts + 90)
                after_reply = engine.get_state()
                self.assertEqual(after_reply.consecutive_ignored, 0)
                self.assertAlmostEqual(after_reply.mood_fast, fg_after_proactive[0], places=9)
                self.assertEqual(after_reply.updated_at, int(fg_after_proactive[2]))

                # 夜间反思与周度漂移在 LLM 挂起期间同样与前台 observe_signal 交错，验证零覆盖
                fg_after_reflection: list[float] = []

                async def _interleaved_reflection_llm(prompt: str, schema: dict) -> dict:
                    del prompt
                    fg2 = engine.observe_signal(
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
                    state_engine=engine,
                    timeline=store.timeline,
                    interests=store.interests,
                    preset=preset,
                    reflection_prompt_path=REFLECTION_PROMPT_PATH,
                    drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                    llm_caller=_interleaved_reflection_llm,
                )
                ref_ts = base_ts + 10 * 3600
                ref_res = asyncio.run(svc.run_daily_reflection(now_ts=ref_ts, force=True))
                self.assertIsNotNone(ref_res)
                after_ref = engine.get_state()
                self.assertAlmostEqual(after_ref.mood_fast, fg_after_reflection[0], places=9)
                self.assertAlmostEqual(after_ref.energy, fg_after_reflection[1], places=9)
                self.assertEqual(after_ref.updated_at, int(fg_after_reflection[2]))
                self.assertEqual(after_ref.last_reflection_ts, ref_ts)
                self.assertAlmostEqual(after_ref.tomorrow_mood_bias, 5.0, places=6)

                drift_ts = ref_ts + 60
                drift_res = asyncio.run(svc.run_weekly_drift_check(now_ts=drift_ts, force=True))
                self.assertIsNotNone(drift_res)
                after_drift = engine.get_state()
                self.assertAlmostEqual(after_drift.mood_fast, fg_after_reflection[0], places=9)
                self.assertAlmostEqual(after_drift.energy, fg_after_reflection[1], places=9)
                self.assertEqual(after_drift.updated_at, int(fg_after_reflection[2]))
                self.assertEqual(after_drift.last_drift_check_ts, drift_ts)
            finally:
                store.close()

    def test_proactive_share_send_failure_does_not_dirty_state_and_allows_retry(self) -> None:
        class _ConfigurableSendAdapter(PlatformAdapter):
            platform_name = "qq"

            def __init__(self, caps: AdapterCapabilities) -> None:
                self.capabilities = caps
                self.outcomes: list[ExternalMessageId | None | Exception] = []
                self.attempts: list[tuple[str, str, bool]] = []

            async def send_text(
                self,
                *,
                target_id: str,
                text: str,
                is_private: bool,
                reply_message_id: ExternalMessageIdInput = None,
            ) -> ExternalMessageId | None:
                del reply_message_id
                self.attempts.append((target_id, text, is_private))
                outcome = self.outcomes.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

        with tempfile.TemporaryDirectory() as td:
            preset = preview_fixture_persona(Path(td) / "instances")
            store = MemoryStore(Path(td) / "memory.db")
            try:
                engine = StateEngine(
                    store.db,
                    knobs=preset.knobs,
                    cue_overrides=preset.cue_overrides,
                    rng=random.Random(23),
                )
                base_ts = int(datetime(2026, 12, 26, 14, 0).timestamp())
                st = engine.get_state()
                st.energy = 85.0
                st.social_battery = 85.0
                st.satiety = 80.0
                st.satiety_updated_at = base_ts
                st.activity_mode = "活跃"
                st.last_active_ts = base_ts
                engine.save_state(st)

                mat_id = store.timeline.add_event(
                    event_type="chat_highlight",
                    first_person_summary="聊到了星际公民新飞船涂装",
                    sanitized_source_platform="qq",
                    timestamp=base_ts - 600,
                )

                async def _strong_llm(prompt: str, schema: dict) -> dict:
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
                    state_engine=engine,
                    timeline=store.timeline,
                    preset=preset,
                    prompt_path=PROACTIVE_PROMPT_PATH,
                    llm_caller=_strong_llm,
                    rng=random.Random(23),
                )
                adapter = _ConfigurableSendAdapter(
                    AdapterCapabilities(
                        supports_proactive=True,
                        proactive_window_hours=24,
                        supports_markdown=False,
                        is_public_channel=False,
                    )
                )
                adapter.outcomes = [
                    None,
                    "",
                    RuntimeError("gateway_disconnected"),
                    "msg-ok-1",
                ]

                failure_cases = [
                    (base_ts, "send_failed"),
                    (base_ts + 3700, "send_failed"),
                    (base_ts + 7400, "send_error"),
                ]
                for attempt_ts, expected_reason in failure_cases:
                    st = engine.get_state()
                    st.energy = 85.0
                    st.social_battery = 85.0
                    st.satiety = 80.0
                    st.satiety_updated_at = attempt_ts
                    st.activity_mode = "活跃"
                    st.last_active_ts = attempt_ts
                    engine.save_state(st)

                    dec = asyncio.run(
                        scheduler.evaluate_and_maybe_send(
                            adapter=adapter,
                            target_session_id="qq:dm:10001",
                            last_chat_ts=attempt_ts - 1800,
                            now_ts=attempt_ts,
                            local_hour=15,
                        )
                    )
                    self.assertFalse(dec.sent)
                    self.assertEqual(dec.blocked_reason, expected_reason)
                    self.assertEqual(dec.material_id, str(mat_id))
                    self.assertEqual(engine.get_state().consecutive_ignored, 0)
                    unshared = store.timeline.get_unshared_events(event_types=("chat_highlight",))
                    self.assertEqual([ev.id for ev in unshared], [mat_id])
                    proactive_events = store.timeline.get_events_between(
                        0,
                        attempt_ts + 10,
                        event_types=("proactive_share",),
                    )
                    self.assertEqual(proactive_events, [])

                # 网关恢复并返回有效消息 ID 后，同一素材可成功重试并推进状态
                retry_ts = base_ts + 11100
                st = engine.get_state()
                st.energy = 85.0
                st.social_battery = 85.0
                st.satiety = 80.0
                st.satiety_updated_at = retry_ts
                st.activity_mode = "活跃"
                st.last_active_ts = retry_ts
                engine.save_state(st)

                dec_ok = asyncio.run(
                    scheduler.evaluate_and_maybe_send(
                        adapter=adapter,
                        target_session_id="qq:dm:10001",
                        last_chat_ts=retry_ts - 1800,
                        now_ts=retry_ts,
                        local_hour=16,
                    )
                )
                self.assertTrue(dec_ok.sent)
                self.assertEqual(dec_ok.material_id, str(mat_id))
                self.assertEqual(len(adapter.attempts), 4)
                self.assertEqual(engine.get_state().consecutive_ignored, 1)
                self.assertEqual(
                    store.timeline.get_unshared_events(event_types=("chat_highlight",)),
                    [],
                )
                proactive_events = store.timeline.get_events_between(
                    0,
                    retry_ts + 10,
                    event_types=("proactive_share",),
                )
                self.assertEqual(len(proactive_events), 1)
            finally:
                store.close()

    def test_proactive_share_outbound_intent_prevents_crash_duplicate_while_preserving_retry(
        self,
    ) -> None:
        """QQ 主动分享接入 outbound_intents：明确失败可重试，发送后崩溃重启转 aborted 绝不重发，且不误伤 B 站意图。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            preset = preview_fixture_persona(root / "instances")
            store = MemoryStore(root / "memory.db")
            try:
                from core.memory.runtime_state_store import OutboundIntentStatus

                engine = StateEngine(
                    store.db,
                    knobs=preset.knobs,
                    cue_overrides=preset.cue_overrides,
                    rng=random.Random(17),
                )
                base_ts = int(datetime(2026, 12, 30, 15, 0).timestamp())
                mat_retry = store.timeline.add_event(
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

                class _FlakyAdapter(_StubAdapter):
                    def __init__(self, caps: AdapterCapabilities) -> None:
                        super().__init__(caps)
                        self.outcomes: list[Any] = []
                        self.attempts: list[str] = []

                    async def send_text(
                        self,
                        *,
                        target_id: str,
                        text: str,
                        is_private: bool,
                        reply_message_id: Any = None,
                    ) -> str | None:
                        self.attempts.append(text)
                        outcome = self.outcomes.pop(0)
                        if isinstance(outcome, Exception):
                            raise outcome
                        return outcome

                caps = AdapterCapabilities(
                    supports_proactive=True,
                    proactive_window_hours=24,
                    supports_markdown=False,
                    is_public_channel=False,
                )
                adapter = _FlakyAdapter(caps)
                adapter.outcomes = [RuntimeError("gateway_down"), None, "qq-msg-777"]

                scheduler = LifecycleScheduler(
                    state_engine=engine,
                    timeline=store.timeline,
                    preset=preset,
                    prompt_path=PROACTIVE_PROMPT_PATH,
                    llm_caller=fake_llm,
                    rng=random.Random(17),
                    runtime_state_repo=store.runtime_state,
                )

                # 1. 前两次明确失败 -> 记录 failed，素材保持未分享且允许重试
                for idx, (attempt_ts, expected_reason) in enumerate(
                    [(base_ts, "send_error"), (base_ts + 3700, "send_failed")],
                    start=1,
                ):
                    st = engine.get_state()
                    st.energy = 85.0
                    st.social_battery = 85.0
                    st.satiety = 80.0
                    st.satiety_updated_at = attempt_ts
                    st.activity_mode = "活跃"
                    st.last_active_ts = attempt_ts
                    engine.save_state(st)

                    dec = asyncio.run(
                        scheduler.evaluate_and_maybe_send(
                            adapter=adapter,
                            target_session_id="qq:dm:10001",
                            last_chat_ts=attempt_ts - 600,
                            now_ts=attempt_ts,
                            local_hour=15,
                        )
                    )
                    self.assertFalse(dec.sent)
                    self.assertEqual(dec.blocked_reason, expected_reason)
                    intent = store.runtime_state.get_outbound_intent(
                        f"proactive:mat:{mat_retry}:try:{idx}"
                    )
                    self.assertIsNotNone(intent)
                    assert intent is not None
                    self.assertEqual(intent.status, OutboundIntentStatus.FAILED)

                # 第 3 次成功 -> try:3 标记 sent 且写入 external_ref
                ok_ts = base_ts + 7400
                st = engine.get_state()
                st.energy = 85.0
                st.social_battery = 85.0
                st.satiety = 80.0
                st.satiety_updated_at = ok_ts
                st.activity_mode = "活跃"
                st.last_active_ts = ok_ts
                engine.save_state(st)

                dec_ok = asyncio.run(
                    scheduler.evaluate_and_maybe_send(
                        adapter=adapter,
                        target_session_id="qq:dm:10001",
                        last_chat_ts=ok_ts - 600,
                        now_ts=ok_ts,
                        local_hour=16,
                    )
                )
                self.assertTrue(dec_ok.sent)
                sent_intent = store.runtime_state.get_outbound_intent(
                    f"proactive:mat:{mat_retry}:try:3"
                )
                self.assertIsNotNone(sent_intent)
                assert sent_intent is not None
                self.assertEqual(sent_intent.status, OutboundIntentStatus.SENT)
                self.assertEqual(sent_intent.external_ref, "qq-msg-777")

                # 2. 模拟新素材在发送后、mark_outbound_sent/mark_shared 前崩溃（遗留 pending）
                mat_crash = store.timeline.add_event(
                    event_type="chat_highlight",
                    first_person_summary="刚看到一场很精彩的游戏比赛",
                    sanitized_source_platform="qq",
                    timestamp=ok_ts + 100,
                )
                crash_key = f"proactive:mat:{mat_crash}:try:1"
                claim = store.runtime_state.claim_outbound_intent(
                    intent_key=crash_key,
                    platform="qq",
                    session_id="qq:dm:10001",
                    now_ts=ok_ts + 200,
                )
                self.assertTrue(claim.claimed)
                # 同时写入一条 B 站 pending 意图，验证不会被主动分享重启恢复误伤
                bili_claim = store.runtime_state.claim_outbound_intent(
                    intent_key="bili:approval:99",
                    platform="bilibili",
                    session_id="bilibili:thread:opaque_99",
                    now_ts=ok_ts + 200,
                )
                self.assertTrue(bili_claim.claimed)

                # 重启：重建 LifecycleScheduler，自动将遗留 proactive pending 转为 aborted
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
                    state_engine=engine,
                    timeline=store.timeline,
                    preset=preset,
                    prompt_path=PROACTIVE_PROMPT_PATH,
                    llm_caller=counting_llm,
                    rng=random.Random(19),
                    runtime_state_repo=store.runtime_state,
                )

                aborted_intent = store.runtime_state.get_outbound_intent(crash_key)
                self.assertIsNotNone(aborted_intent)
                assert aborted_intent is not None
                self.assertEqual(aborted_intent.status, OutboundIntentStatus.ABORTED)
                self.assertEqual(aborted_intent.error_category, "crash_uncertain")

                bili_still_pending = store.runtime_state.get_outbound_intent("bili:approval:99")
                self.assertIsNotNone(bili_still_pending)
                assert bili_still_pending is not None
                self.assertEqual(bili_still_pending.status, OutboundIntentStatus.PENDING)

                # 重启后评估：崩溃素材被 0 Token 过滤，绝不调用 LLM 也绝不重发
                after_restart_ts = ok_ts + 4000
                st = engine.get_state()
                st.energy = 85.0
                st.social_battery = 85.0
                st.satiety = 80.0
                st.satiety_updated_at = after_restart_ts
                st.activity_mode = "活跃"
                st.last_active_ts = after_restart_ts
                engine.save_state(st)

                attempts_before = len(adapter.attempts)
                dec_after = asyncio.run(
                    restarted.evaluate_and_maybe_send(
                        adapter=adapter,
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
                self.assertEqual(len(adapter.attempts), attempts_before)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
