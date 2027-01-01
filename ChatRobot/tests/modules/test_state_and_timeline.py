"""MUAI Phase 1 单元测试：全局状态机、单群限幅、快回弹、跨会话隔离、P1–P7 与动静分离模板。"""

from __future__ import annotations

import random
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from core.config import DIALOGUE_CUE_TEMPLATE_PATH
from core.memory import LATEST_SCHEMA_VERSION, MemoryStore
from core.persona import (
    MAX_GROUP_WINDOW_MOOD_DELTA,
    MAX_GROUP_WINDOW_SOCIAL_DELTA,
    PUBLIC_ALLOWED_CUE_LEVELS,
    DialogueCueRenderer,
    PhysicalSignal,
    StateEngine,
)
from core.persona.cue_renderer import _complete_sentence
from core.persona.state_math import DEFAULT_SATIETY, MAX_GLOBAL_WINDOW_ENERGY_DELTA
from tests.support import preview_fixture_persona

_FORBIDDEN_PSYCH_RE = re.compile(r"本我|自我|超我|\b(?:Id|Ego|Superego)\b")
_FORBIDDEN_SLASH_COMMENT_RE = re.compile(r"(?m)(?:^|\s)//")
_FORBIDDEN_JSON_BLOCK_RE = re.compile(r"```\s*json\b", re.IGNORECASE)
_FORBIDDEN_HARDCODED_NAMES_RE = re.compile(r"极其猫|及其猫|暮暮|糖猫")


class TestStateAndTimeline(unittest.TestCase):
    def _make_engine(
        self,
        tmp_dir: str,
        seed: int = 42,
    ) -> tuple[MemoryStore, StateEngine]:
        preset = preview_fixture_persona(Path(tmp_dir) / "instances")
        store = MemoryStore(Path(tmp_dir) / "memory.db")
        try:
            engine = StateEngine(
                store.db,
                knobs=preset.knobs,
                cue_overrides=preset.cue_overrides,
                rng=random.Random(seed),
            )
            return store, engine
        except Exception:
            store.close()
            raise

    def test_recent_memory_keeps_sentence_boundary_and_slim_tail_is_minimal(self) -> None:
        summary = "刚看了一个时长约5分钟的视频；看到有趣的AI整活视频，忍不住想分享给主人"
        self.assertEqual(_complete_sentence(summary, max_chars=18), "刚看了一个时长约5分钟的视频；")

        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                event_id = store.timeline.add_event(
                    event_type="watched_video",
                    first_person_summary=summary,
                    sanitized_source_platform="qq",
                )
                cue = engine.synthesize_tone_cue(
                    PhysicalSignal(
                        session_id="qq:group:100001",
                        user_id="qq:user:10001",
                        text="视频",
                        now_ts=1_700_000_100,
                        local_hour=19,
                    )
                )
                tail = DialogueCueRenderer(DIALOGUE_CUE_TEMPLATE_PATH).render_dynamic_tail(
                    cue,
                    store.timeline.get_recent_events(limit=1),
                    slim=True,
                    somatic_cue="",
                )
                self.assertNotIn("[此刻状态]", tail)
                self.assertIn("时长约5分钟的视频；", tail)
                self.assertNotIn("时长约5分钟的；", tail)
                self.assertGreater(event_id, 0)
            finally:
                store.close()

    def test_single_group_spam_window_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                base_ts = 1_700_000_000
                init = engine.get_state()
                for i in range(100):
                    engine.observe_signal(
                        PhysicalSignal(
                            session_id="qq:group:100001",
                            user_id=f"qq:user:{20000 + i}",
                            text="崩溃好累烦死寄了!!!" * 3,
                            now_ts=base_ts + i * 9,  # 100 条分布在 15 分钟内
                            local_hour=15,
                            burst_count=5,
                            is_reply_or_followup=False,
                        )
                    )
                after = engine.get_state()
                self.assertLessEqual(abs(after.mood - init.mood), MAX_GROUP_WINDOW_MOOD_DELTA + 0.5)
                self.assertLessEqual(
                    init.social_battery - after.social_battery,
                    MAX_GROUP_WINDOW_SOCIAL_DELTA + 0.5,
                )
            finally:
                store.close()

    def test_low_social_battery_vs_low_energy_and_command_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                # 场景 A：低 social_battery（精力充足）
                st = engine.get_state()
                st.energy = 75.0
                st.social_battery = 18.0
                st.activity_mode = "摸鱼"
                engine.save_state(st)

                group_sig = PhysicalSignal(
                    session_id="qq:group:100001",
                    user_id="qq:user:20001",
                    text="今天吃啥呀",
                    now_ts=1_700_000_100,
                    local_hour=15,
                )
                owner_sig = PhysicalSignal(
                    session_id="qq:dm:10001",
                    user_id="qq:user:10001",
                    text="在忙吗",
                    now_ts=1_700_000_100,
                    local_hour=15,
                    is_owner_dm=True,
                )

                group_gate = engine.evaluate_response_gate(group_sig)
                owner_gate = engine.evaluate_response_gate(owner_sig)
                self.assertLessEqual(group_gate.threshold_multiplier, 0.35)
                self.assertTrue(owner_gate.should_respond)
                self.assertEqual(owner_gate.reason, "owner_dm_social_leniency")

                # 主人私聊命中 P2，且连续两轮不重复同一 cue_id
                cue1 = engine.synthesize_tone_cue(owner_sig)
                cue2 = engine.synthesize_tone_cue(owner_sig)
                self.assertEqual(cue1.level, "P2")
                self.assertEqual(cue2.level, "P2")
                self.assertNotEqual(cue1.cue_id, cue2.cue_id)

                # 场景 B：低 energy / 休眠期，owner_dm 同样不放宽并命中 P1
                st.energy = 15.0
                st.activity_mode = "休眠"
                engine.save_state(st)

                sleep_owner_sig = PhysicalSignal(
                    session_id="qq:dm:10001",
                    user_id="qq:user:10001",
                    text="还没睡吗",
                    now_ts=1_700_000_200,
                    local_hour=3,
                    is_owner_dm=True,
                )
                p1_cue = engine.synthesize_tone_cue(sleep_owner_sig)
                self.assertEqual(p1_cue.level, "P1")

                # 斜杠命令即使在休眠期也必须放行
                cmd_sig = PhysicalSignal(
                    session_id="qq:group:100001",
                    user_id="qq:user:10001",
                    text="/状态",
                    now_ts=1_700_000_210,
                    local_hour=3,
                    is_command=True,
                )
                cmd_gate = engine.evaluate_response_gate(cmd_sig)
                self.assertTrue(cmd_gate.should_respond)
                self.assertTrue(cmd_gate.bypassed_for_command)
            finally:
                store.close()

    def test_cross_session_isolation_public_channel_and_p6_calibration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                secret_cause = "群A私密事件_张三昨晚偷偷买了新飞船"
                engine.observe_signal(
                    PhysicalSignal(
                        session_id="qq:group:111111",
                        user_id="qq:user:222222",
                        text=secret_cause,
                        now_ts=1_700_000_300,
                        local_hour=16,
                    )
                )

                # 写入私密与公开两条时间线
                store.timeline.add_event(
                    event_type="chat_highlight",
                    first_person_summary="私聊里听主人聊了心事",
                    sanitized_source_platform="qq_dm",
                    timestamp=1_700_000_310,
                )
                store.timeline.add_event(
                    event_type="watched_video",
                    first_person_summary="刚看了个有意思的公开科普视频",
                    sanitized_source_platform="public",
                    timestamp=1_700_000_320,
                )

                # 公开只读渠道：严禁私密事件、严禁非白名单档位（仅 P3/P5/P7）
                st = engine.get_state()
                st.social_battery = 20.0
                st.energy = 75.0
                engine.save_state(st)

                pub_sig = PhysicalSignal(
                    session_id="bili:group:9999",
                    user_id="bili:user:8888",
                    text="这个观点不错",
                    now_ts=1_700_000_330,
                    local_hour=16,
                    is_public_channel=True,
                )
                pub_cue = engine.synthesize_tone_cue(pub_sig)
                self.assertIn(pub_cue.level, PUBLIC_ALLOWED_CUE_LEVELS)
                self.assertTrue(pub_cue.cue_id.startswith(f"{pub_cue.level}_pub_"))
                self.assertNotIn("张三", pub_cue.synthesized_tone_cue)

                renderer = DialogueCueRenderer(DIALOGUE_CUE_TEMPLATE_PATH)
                recent_events = store.timeline.get_recent_events(limit=5)
                pub_tail = renderer.render_dynamic_tail(
                    pub_cue, recent_events, is_public_channel=True
                )
                self.assertNotIn("主人聊了心事", pub_tail)
                self.assertIn("公开科普视频", pub_tail)

                # 校准写入低落线索后，安静短消息命中 P6
                st.social_battery = 80.0
                st.energy = 80.0
                st.mood_slow = 55.0
                st.mood_fast = 0.0
                engine.save_state(st)
                engine.apply_reflection_calibration(
                    tomorrow_mood_shift=-1,
                    owner_signal_note="话少但可能压着事",
                    now_ts=1_700_000_400,
                    signal_ttl_hours=24,
                )
                quiet_sig = PhysicalSignal(
                    session_id="qq:dm:10001",
                    user_id="qq:user:10001",
                    text="嗯还好",
                    now_ts=1_700_000_500,
                    local_hour=14,
                    sender_avg_chars=20.0,
                    is_owner_dm=True,
                )
                p6_cue = engine.synthesize_tone_cue(quiet_sig)
                self.assertEqual(p6_cue.level, "P6")
            finally:
                store.close()

    def test_fixed_prefix_byte_identical_and_template_lint(self) -> None:
        raw_tpl = DIALOGUE_CUE_TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIsNone(_FORBIDDEN_PSYCH_RE.search(raw_tpl))
        self.assertIsNone(_FORBIDDEN_SLASH_COMMENT_RE.search(raw_tpl))
        self.assertIsNone(_FORBIDDEN_JSON_BLOCK_RE.search(raw_tpl))
        self.assertIsNone(_FORBIDDEN_HARDCODED_NAMES_RE.search(raw_tpl))

        with tempfile.TemporaryDirectory() as td:
            preset = preview_fixture_persona(Path(td) / "instances")
            renderer = DialogueCueRenderer(DIALOGUE_CUE_TEMPLATE_PATH)

            prefix_1 = renderer.render_fixed_prefix(preset)
            prefix_2 = renderer.render_fixed_prefix(preset)
            self.assertEqual(prefix_1, prefix_2)
            self.assertEqual(prefix_1.encode("utf-8"), prefix_2.encode("utf-8"))
            self.assertIn(f"你是「{preset.display_name}」", prefix_1)
            self.assertNotIn("2026-", prefix_1)

    def test_timeline_repository_crud_and_shared_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory.db")
            try:
                ev1 = store.timeline.add_event(
                    event_type="chat_highlight",
                    first_person_summary="刚才群里聊到新版本更新挺热闹",
                    sanitized_source_platform="qq",
                    source_ref_id="msg:101",
                    mood_tag="lively",
                    timestamp=1_700_000_100,
                )
                ev2 = store.timeline.add_event(
                    event_type="daily_diary",
                    first_person_summary="今天整体挺轻松的",
                    sanitized_source_platform="internal",
                    source_ref_id="day:2026-12-24",
                    mood_tag="calm",
                    timestamp=1_700_000_200,
                )
                self.assertEqual(store.timeline.count_events(), 2)
                self.assertEqual(len(store.timeline.get_unshared_events()), 2)

                self.assertTrue(store.timeline.mark_shared(ev1, shared_at=1_700_000_300))
                unshared = store.timeline.get_unshared_events()
                self.assertEqual([e.id for e in unshared], [ev2])

                between = store.timeline.get_events_between(1_700_000_050, 1_700_000_150)
                self.assertEqual([e.id for e in between], [ev1])
            finally:
                store.close()

    def test_passby_does_not_drain_energy_and_global_window_clamps_multi_group(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                base_ts = 1_700_000_000
                st = engine.get_state()
                st.energy = 32.0  # 处于偏低犯困边缘
                st.social_battery = 20.0
                st.last_active_ts = base_ts
                st.updated_at = base_ts
                engine.save_state(st)

                # 1) 路过围观消息（engaged=False）每隔 2 分钟刷一次，持续 12 分钟：
                # 不扣精力、不扣社交电量、不刷新 last_active_ts，且不会因频繁调用重复计息
                for i in range(1, 7):
                    engine.observe_signal(
                        PhysicalSignal(
                            session_id=f"qq:group:{100000 + i}",
                            user_id=f"qq:user:{20000 + i}",
                            text="路过水群闲聊一句",
                            now_ts=base_ts + i * 120,
                            local_hour=15,
                        ),
                        engaged=False,
                    )
                after_passby = engine.get_state()
                self.assertEqual(after_passby.last_active_ts, base_ts)
                # 12 分钟内仅前 5 分钟后（约 8 分钟）按 ~5/h 回血，增量应合理（约 +0.7），绝不重复计息飙升
                self.assertGreater(after_passby.energy, 32.0)
                self.assertLess(after_passby.energy, 34.0)
                self.assertGreater(after_passby.social_battery, 20.0)
                self.assertLess(after_passby.social_battery, 30.0)

                # 2) 5 个活跃群同时触发实际互动（engaged=True），20 分钟内全局精力消耗不得超过 MAX_GLOBAL_WINDOW_ENERGY_DELTA
                start_energy = after_passby.energy
                t_active = base_ts + 2000
                for g_idx in range(5):
                    for m_idx in range(15):
                        engine.observe_signal(
                            PhysicalSignal(
                                session_id=f"qq:group:{300000 + g_idx}",
                                user_id=f"qq:user:{40000 + m_idx}",
                                text="直呼聊天测试",
                                now_ts=t_active + g_idx * 10 + m_idx * 3,
                                local_hour=15,
                                burst_count=4,
                                is_direct_call=True,
                            ),
                            engaged=True,
                        )
                after_multi = engine.get_state()
                self.assertLessEqual(
                    start_energy - after_multi.energy,
                    MAX_GLOBAL_WINDOW_ENERGY_DELTA + 0.5,
                )
            finally:
                store.close()

    def test_low_battery_probabilistic_rest_period(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td, seed=1)
            try:
                base_ts = 1_700_000_000
                st = engine.get_state()
                st.energy = 80.0
                st.social_battery = 10.0  # 低社交电量，触发概率约 57%
                st.activity_mode = "摸鱼"
                engine.save_state(st)

                # 连续抽样直到命中低电量静默休整期
                entered = False
                for step in range(20):
                    gate = engine.evaluate_response_gate(
                        PhysicalSignal(
                            session_id="qq:group:100001",
                            user_id="qq:user:20001",
                            text="在吗在吗",
                            now_ts=base_ts + step,
                            local_hour=15,
                            is_direct_call=True,
                        )
                    )
                    if gate.reason == "low_battery_rest_period":
                        entered = True
                        self.assertFalse(gate.should_respond)
                        break
                self.assertTrue(entered, "低电量下应概率触发静默休整期")

                # 休整期内普通群聊持续拦截，但斜杠命令与主人私聊仍放行
                during_ts = engine._low_battery_rest_until_ts - 60
                grp_during = engine.evaluate_response_gate(
                    PhysicalSignal(
                        session_id="qq:group:100001",
                        user_id="qq:user:20001",
                        text="再叫一声",
                        now_ts=during_ts,
                        local_hour=15,
                        is_direct_call=True,
                    )
                )
                self.assertFalse(grp_during.should_respond)
                self.assertEqual(grp_during.reason, "low_battery_rest_period")

                cmd_during = engine.evaluate_response_gate(
                    PhysicalSignal(
                        session_id="qq:group:100001",
                        user_id="qq:user:10001",
                        text="/状态",
                        now_ts=during_ts,
                        local_hour=15,
                        is_command=True,
                    )
                )
                self.assertTrue(cmd_during.should_respond)
                self.assertTrue(cmd_during.bypassed_for_command)

                owner_during = engine.evaluate_response_gate(
                    PhysicalSignal(
                        session_id="qq:dm:10001",
                        user_id="qq:user:10001",
                        text="主人私聊",
                        now_ts=during_ts,
                        local_hour=15,
                        is_owner_dm=True,
                    )
                )
                self.assertTrue(owner_during.should_respond)

                # 休整期结束后（电量恢复）自动解除静默
                after_ts = engine._low_battery_rest_until_ts + 10
                st.social_battery = 75.0
                st.activity_mode = "活跃"
                engine.save_state(st)
                grp_after = engine.evaluate_response_gate(
                    PhysicalSignal(
                        session_id="qq:group:100001",
                        user_id="qq:user:20001",
                        text="缓过来了吗",
                        now_ts=after_ts,
                        local_hour=15,
                    )
                )
                self.assertTrue(grp_after.should_respond)
                self.assertEqual(grp_after.reason, "normal")
            finally:
                store.close()

    def test_v4_schema_and_default_satiety_state_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                self.assertEqual(store.db.schema_version, LATEST_SCHEMA_VERSION)
                self.assertGreaterEqual(store.db.schema_version, 7)
                st = engine.get_state()
                self.assertAlmostEqual(st.satiety, DEFAULT_SATIETY)
                self.assertEqual(st.last_fed_at, 0)
                self.assertEqual(st.last_food, "")
                self.assertEqual(st.satiety_updated_at, 0)
                self.assertAlmostEqual(st.mood_fast, 0.0)
                self.assertAlmostEqual(st.mood_slow, engine.knobs.mood_baseline)
                self.assertGreater(st.activity_mode_since, 0)
            finally:
                store.close()

    def test_v7_dual_scale_state_columns_persistence_and_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                st = engine.get_state()
                st.mood_fast = -12.5
                st.mood_slow = 68.5
                st.activity_mode_since = 1_700_123_456
                engine.save_state(st)

                reloaded = StateEngine(store.db, knobs=engine.knobs).get_state()
                self.assertAlmostEqual(reloaded.mood_fast, -12.5)
                self.assertAlmostEqual(reloaded.mood_slow, 68.5)
                self.assertAlmostEqual(reloaded.mood, 56.0)
                self.assertEqual(reloaded.activity_mode_since, 1_700_123_456)

                # 验证上下界钳制：mood_fast [-20, 20]、mood_slow [0, 100]、activity_mode_since >= 0
                reloaded.mood_fast = 99.0
                reloaded.mood_slow = 150.0
                reloaded.activity_mode_since = -42
                engine.save_state(reloaded)
                clamped_high = engine.get_state()
                self.assertAlmostEqual(clamped_high.mood_fast, 20.0)
                self.assertAlmostEqual(clamped_high.mood_slow, 100.0)
                self.assertEqual(clamped_high.activity_mode_since, 0)

                clamped_high.mood_fast = -99.0
                clamped_high.mood_slow = -15.0
                engine.save_state(clamped_high)
                clamped_low = engine.get_state()
                self.assertAlmostEqual(clamped_low.mood_fast, -20.0)
                self.assertAlmostEqual(clamped_low.mood_slow, 0.0)
            finally:
                store.close()

    def test_advance_time_sliced_overnight_energy_recovery_and_daytime_caps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                # 1) 跨夜关机（23:00 -> 次日 09:00，未显式传 local_hour）：
                # 即使醒来时刻 09:00 不在 sleep_hours，分段积分仍计入夜间休眠段并恢复至 100.0
                sleep_start = int(datetime(2026, 6, 1, 23, 0, 0).timestamp())
                wake_morning = int(datetime(2026, 6, 2, 9, 0, 0).timestamp())
                st = engine.get_state()
                st.energy = 20.0
                st.satiety = 80.0
                st.satiety_updated_at = sleep_start
                st.last_active_ts = sleep_start
                st.updated_at = sleep_start
                engine.save_state(st)

                morning_state = engine.advance_time(
                    wake_morning,
                    persist=True,
                    update_last_active=False,
                )
                self.assertAlmostEqual(morning_state.energy, 100.0)

                # 2) 纯白天静默长跨度（10:00 -> 20:00，非饥饿）：受白天上限 90.0 约束
                day_start = int(datetime(2026, 6, 2, 10, 0, 0).timestamp())
                day_end = int(datetime(2026, 6, 2, 20, 0, 0).timestamp())
                st2 = engine.get_state()
                st2.energy = 55.0
                st2.satiety = 95.0
                st2.satiety_updated_at = day_start
                st2.last_active_ts = day_start
                st2.updated_at = day_start
                engine.save_state(st2)

                day_non_hungry = engine.advance_time(
                    day_end,
                    persist=True,
                    update_last_active=False,
                )
                self.assertAlmostEqual(day_non_hungry.energy, 90.0)

                # 3) 纯白天静默长跨度（饥饿状态）：受饥饿白天上限 75.0 约束
                st3 = engine.get_state()
                st3.energy = 40.0
                st3.satiety = 10.0
                st3.satiety_updated_at = day_start
                st3.last_active_ts = day_start
                st3.updated_at = day_start
                engine.save_state(st3)

                day_hungry = engine.advance_time(
                    day_end,
                    persist=True,
                    update_last_active=False,
                )
                self.assertAlmostEqual(day_hungry.energy, 75.0)

                # 4) 显式传入 local_hour=15 保持旧单点兼容行为（不走跨夜分段积分）
                st4 = engine.get_state()
                st4.energy = 20.0
                st4.satiety = 90.0
                st4.satiety_updated_at = sleep_start
                st4.last_active_ts = sleep_start
                st4.updated_at = sleep_start
                engine.save_state(st4)

                explicit_hour_state = engine.advance_time(
                    wake_morning,
                    local_hour=15,
                    persist=True,
                    update_last_active=False,
                )
                # 10h * 5/h * rate <= 90.0，绝不因跨夜而直达 100.0
                self.assertLessEqual(explicit_hour_state.energy, 90.0)
                self.assertGreater(explicit_hour_state.energy, 20.0)
            finally:
                store.close()

    def test_affect_flavors_narrow_atomic_rw_preserves_water_levels_and_degrades_corrupt_json(
        self,
    ) -> None:
        from core.persona.affect_flavors import (
            MAX_AFFECT_JSON_BYTES,
            AffectStimulus,
            FlavorStateSnapshot,
            apply_affect_stimuli,
            serialize_flavor_snapshot,
        )

        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                t0 = 1_768_100_000
                # 1) 初始化常规水位并保存
                st = engine.get_state()
                st.mood_slow = 64.0
                st.mood_fast = 5.5
                st.energy = 73.0
                st.social_battery = 61.0
                st.satiety = 68.0
                st.updated_at = t0
                engine.save_state(st)

                # 默认空快照
                self.assertEqual(engine.get_affect_flavors().active, ())

                # 2) 窄字段原子写入 affect_flavors_json，严禁覆写水位或 updated_at
                snap = apply_affect_stimuli(
                    FlavorStateSnapshot(),
                    (AffectStimulus("joy_smug", delta=0.50),),
                    now_ts=t0 + 100,
                    owner_message_text="干得好真棒",
                    is_owner_turn=True,
                )
                payload = serialize_flavor_snapshot(snap)
                self.assertTrue(engine.save_affect_flavors_json(payload))

                after_narrow = engine.get_state()
                self.assertAlmostEqual(after_narrow.mood_slow, 64.0)
                self.assertAlmostEqual(after_narrow.mood_fast, 5.5)
                self.assertAlmostEqual(after_narrow.mood, 69.5)
                self.assertAlmostEqual(after_narrow.energy, 73.0)
                self.assertAlmostEqual(after_narrow.social_battery, 61.0)
                self.assertAlmostEqual(after_narrow.satiety, 68.0)
                self.assertEqual(after_narrow.updated_at, t0)

                loaded = engine.get_affect_flavors()
                self.assertEqual(len(loaded.active), 1)
                self.assertEqual(loaded.active[0].flavor_id, "joy_smug")

                # 3) save_state() 绝不覆写 affect_flavors_json
                after_narrow.energy = 50.0
                after_narrow.updated_at = t0 + 200
                engine.save_state(after_narrow)
                loaded_after_save_state = engine.get_affect_flavors()
                self.assertEqual(len(loaded_after_save_state.active), 1)
                self.assertEqual(loaded_after_save_state.active[0].flavor_id, "joy_smug")

                # 4) 超 8192 字节与非法 JSON 拒绝落盘并保留原值
                oversized = '{"v":1,"pad":"' + ("a" * (MAX_AFFECT_JSON_BYTES + 32)) + '"}'
                with self.assertLogs("core.persona.state", level="WARNING"):
                    self.assertFalse(engine.save_affect_flavors_json(oversized))
                    self.assertFalse(engine.save_affect_flavors_json("{broken-json"))
                self.assertEqual(len(engine.get_affect_flavors().active), 1)

                # 5) get_affect_readonly_summary 透传 offline_gap_detected 且绝不写入数据库
                summary = engine.get_affect_readonly_summary(
                    now_ts=t0 + 120,
                    enabled=True,
                    offline_gap_detected=True,
                )
                self.assertTrue(summary.offline_gap_detected)
                self.assertTrue(summary.has_active)
                self.assertEqual(summary.dominant_polarity, "positive")
                raw_db_json = str(
                    store.db.conn.execute(
                        "SELECT affect_flavors_json FROM global_state WHERE id = 1"
                    ).fetchone()[0]
                )
                self.assertNotIn("offline_gap_detected", raw_db_json)

                # 6) 数据库中出现损坏 JSON 时静默降级为空快照并记 WARNING
                with store.db.lock, store.db.conn:
                    store.db.conn.execute(
                        "UPDATE global_state SET affect_flavors_json = ? WHERE id = 1",
                        ("{corrupt-affect-json",),
                    )
                with self.assertLogs("core.persona.state", level="WARNING"):
                    degraded = engine.get_affect_flavors()
                self.assertEqual(degraded.active, ())
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
