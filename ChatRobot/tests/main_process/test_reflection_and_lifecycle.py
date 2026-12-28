"""MUAI 夜间反思、周度漂移与主动分享硬门禁单元测试。"""

from __future__ import annotations

import asyncio
import random
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
