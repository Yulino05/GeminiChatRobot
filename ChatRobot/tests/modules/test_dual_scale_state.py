"""v0.6.3 双尺度情绪稳态方程与施密特迟滞 activity_mode 纯计算单元测试。"""

from __future__ import annotations

import math
import random
import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401
from core.memory import MemoryStore
from core.persona import PresetKnobs, StateEngine
from core.persona.state_math import (
    FAST_WINDOW_SECONDS,
    HYSTERESIS_MIN_REST_SECONDS,
    MAX_FAST_WINDOW_MOOD_DELTA,
    MAX_GLOBAL_WINDOW_MOOD_DELTA,
    MAX_GROUP_WINDOW_MOOD_DELTA,
    MOOD_FAST_MAX,
    MOOD_FAST_MIN,
    PUBLIC_CHANNEL_MOOD_DELTA_CAP,
    SLOW_COUPLING_ALPHA,
    TAU_FAST_SECONDS,
    TAU_SLOW_SECONDS,
    PhysicalSignal,
    _derive_activity_mode,
    advance_dual_scale_mood,
    derive_activity_mode_hysteresis,
    derive_effective_mood,
)


class TestDualScaleMoodMath(unittest.TestCase):
    def test_constants_and_derive_effective_mood_clamping(self) -> None:
        self.assertEqual(MOOD_FAST_MIN, -20.0)
        self.assertEqual(MOOD_FAST_MAX, 20.0)
        self.assertEqual(TAU_FAST_SECONDS, 1500.0)
        self.assertEqual(TAU_SLOW_SECONDS, 21600.0)
        self.assertEqual(SLOW_COUPLING_ALPHA, 0.20)
        self.assertEqual(FAST_WINDOW_SECONDS, 300)
        self.assertEqual(MAX_FAST_WINDOW_MOOD_DELTA, 12.0)
        self.assertEqual(PUBLIC_CHANNEL_MOOD_DELTA_CAP, 1.5)
        self.assertEqual(HYSTERESIS_MIN_REST_SECONDS, 1800)

        self.assertAlmostEqual(derive_effective_mood(60.0, 0.0), 60.0)
        self.assertAlmostEqual(derive_effective_mood(60.0, -12.5), 47.5)
        self.assertAlmostEqual(derive_effective_mood(92.0, 15.0), 100.0)
        self.assertAlmostEqual(derive_effective_mood(8.0, -18.0), 0.0)

    def test_fast_mood_25min_exponential_decay_and_bounds_clamping(self) -> None:
        # 输入超出 [-20, 20] 时先钳制再按 tau_fast = 1500s (25min) 指数衰减
        fast_pos, slow_pos, eff_pos = advance_dual_scale_mood(
            45.0,
            60.0,
            target_mood=60.0,
            dt_sec=TAU_FAST_SECONDS,
        )
        self.assertAlmostEqual(fast_pos, 20.0 * math.exp(-1.0), places=9)
        self.assertGreater(slow_pos, 60.0)
        self.assertAlmostEqual(eff_pos, slow_pos + fast_pos, places=9)

        fast_neg, slow_neg, eff_neg = advance_dual_scale_mood(
            -50.0,
            60.0,
            target_mood=60.0,
            dt_sec=TAU_FAST_SECONDS,
        )
        self.assertAlmostEqual(fast_neg, -20.0 * math.exp(-1.0), places=9)
        self.assertLess(slow_neg, 60.0)
        self.assertAlmostEqual(eff_neg, slow_neg + fast_neg, places=9)

        # 3 * tau_fast (75 分钟) 后快情绪衰减至原值的 ~5%
        fast_75m, _, _ = advance_dual_scale_mood(
            20.0,
            60.0,
            target_mood=60.0,
            dt_sec=3.0 * TAU_FAST_SECONDS,
        )
        self.assertAlmostEqual(fast_75m, 20.0 * math.exp(-3.0), places=9)

    def test_slow_mood_6h_ou_rebound_and_fast_to_slow_coupling(self) -> None:
        # M_0 = clamp(mood_baseline + tomorrow_mood_bias, 0, 100)
        mood_baseline = 65.0
        tomorrow_mood_bias = -5.0
        m0 = mood_baseline + tomorrow_mood_bias  # 60.0

        # 无快情绪偏移时，经过 6 小时 (tau_slow = 21600s) 慢心境精确按 OU 因子 exp(-1) 回归 M_0
        fast_after, slow_after, eff_after = advance_dual_scale_mood(
            0.0,
            30.0,
            target_mood=m0,
            dt_sec=TAU_SLOW_SECONDS,
        )
        expected_slow = m0 + (30.0 - m0) * math.exp(-1.0)
        self.assertAlmostEqual(fast_after, 0.0, places=9)
        self.assertAlmostEqual(slow_after, expected_slow, places=9)
        self.assertAlmostEqual(eff_after, expected_slow, places=9)

        # 正向 bias (M_0 = 73.0) 从高位 95.0 向 73.0 回落
        m0_high = mood_baseline + 8.0
        _, slow_from_high, _ = advance_dual_scale_mood(
            0.0,
            95.0,
            target_mood=m0_high,
            dt_sec=TAU_SLOW_SECONDS,
        )
        self.assertAlmostEqual(
            slow_from_high,
            m0_high + (95.0 - m0_high) * math.exp(-1.0),
            places=9,
        )

        # 快 -> 慢正负对称耦合校验
        dt = 1800.0
        d_fast = math.exp(-dt / TAU_FAST_SECONDS)
        d_slow = math.exp(-dt / TAU_SLOW_SECONDS)
        expected_bar = 16.0 * (TAU_FAST_SECONDS / dt) * (1.0 - d_fast)
        expected_pull = SLOW_COUPLING_ALPHA * expected_bar * (1.0 - d_slow)

        _, slow_up, _ = advance_dual_scale_mood(16.0, 60.0, target_mood=60.0, dt_sec=dt)
        _, slow_down, _ = advance_dual_scale_mood(-16.0, 60.0, target_mood=60.0, dt_sec=dt)
        self.assertAlmostEqual(slow_up, 60.0 + expected_pull, places=9)
        self.assertAlmostEqual(slow_down, 60.0 - expected_pull, places=9)

    def test_dt_zero_negative_tiny_and_72h_boundaries_no_nan_or_out_of_bounds(self) -> None:
        # dt = 0 与负 dt：零衰减、无除零，且输入自动钳制至合法域
        for non_positive_dt in (0.0, -0.001, -3600.0):
            f_val, s_val, eff_val = advance_dual_scale_mood(
                88.0,
                120.0,
                target_mood=150.0,
                dt_sec=non_positive_dt,
            )
            self.assertEqual(f_val, 20.0)
            self.assertEqual(s_val, 100.0)
            self.assertEqual(eff_val, 100.0)

            f_low, s_low, eff_low = advance_dual_scale_mood(
                -88.0,
                -25.0,
                target_mood=-10.0,
                dt_sec=non_positive_dt,
            )
            self.assertEqual(f_low, -20.0)
            self.assertEqual(s_low, 0.0)
            self.assertEqual(eff_low, 0.0)

        # 极小 dt = 1e-9 (< 1e-6 解析均值分支) 及跨越 1e-6 分支阈值 (9.9e-7 vs 1.1e-6) 连续无跳变
        f_tiny, s_tiny, eff_tiny = advance_dual_scale_mood(
            15.0,
            55.0,
            target_mood=65.0,
            dt_sec=1e-9,
        )
        f_below, s_below, eff_below = advance_dual_scale_mood(
            15.0,
            55.0,
            target_mood=65.0,
            dt_sec=9.9e-7,
        )
        f_above, s_above, eff_above = advance_dual_scale_mood(
            15.0,
            55.0,
            target_mood=65.0,
            dt_sec=1.1e-6,
        )
        for val in (
            f_tiny,
            s_tiny,
            eff_tiny,
            f_below,
            s_below,
            eff_below,
            f_above,
            s_above,
            eff_above,
        ):
            self.assertTrue(math.isfinite(val))
        self.assertAlmostEqual(f_tiny, 15.0, places=9)
        self.assertAlmostEqual(f_below, f_above, places=8)
        self.assertAlmostEqual(s_below, s_above, places=8)
        self.assertAlmostEqual(eff_below, eff_above, places=8)

        # 极大 dt = 72h：稳定收敛至 M_0，快情绪归零，无 NaN/越界
        f_72h, s_72h, eff_72h = advance_dual_scale_mood(
            -20.0,
            12.0,
            target_mood=63.5,
            dt_sec=72.0 * 3600.0,
        )
        for val in (f_72h, s_72h, eff_72h):
            self.assertTrue(math.isfinite(val))
        self.assertAlmostEqual(f_72h, 0.0, places=9)
        self.assertAlmostEqual(s_72h, 63.5, delta=0.05)
        self.assertAlmostEqual(eff_72h, 63.5, delta=0.05)
        self.assertGreaterEqual(f_72h, MOOD_FAST_MIN)
        self.assertLessEqual(f_72h, MOOD_FAST_MAX)
        self.assertGreaterEqual(s_72h, 0.0)
        self.assertLessEqual(s_72h, 100.0)


class TestActivityModeHysteresis(unittest.TestCase):
    def _count_transitions(
        self,
        initial_mode: str,
        samples: list[tuple[float, float]],
        *,
        local_hour: int = 14,
        sleep_hours: tuple[int, int] = (1, 7),
        start_ts: int = 1_700_000_000,
        step_sec: int = 60,
    ) -> tuple[str, int]:
        mode = initial_mode
        since_ts = start_ts - HYSTERESIS_MIN_REST_SECONDS - 600
        transitions = 0
        for idx, (energy, social) in enumerate(samples):
            now_ts = start_ts + idx * step_sec
            next_mode, changed = derive_activity_mode_hysteresis(
                mode,
                energy=energy,
                social_battery=social,
                local_hour=local_hour,
                sleep_hours=sleep_hours,
                mode_since_ts=since_ts,
                now_ts=now_ts,
            )
            if changed:
                transitions += 1
                mode = next_mode
                since_ts = now_ts
        return mode, transitions

    def test_zero_chatter_in_energy_and_social_deadbands(self) -> None:
        # 1) 精力在 51 <-> 59 震荡（处于 活跃/摸鱼 50..60 死区）
        osc_51_59 = [((51.0 if i % 2 == 0 else 59.0), 80.0) for i in range(40)]
        self.assertEqual(self._count_transitions("活跃", osc_51_59), ("活跃", 0))
        self.assertEqual(self._count_transitions("摸鱼", osc_51_59), ("摸鱼", 0))

        # 2) 精力在 31 <-> 44 震荡（处于 摸鱼/犯困 30..45 死区）
        osc_31_44 = [((31.0 if i % 2 == 0 else 44.0), 80.0) for i in range(40)]
        self.assertEqual(self._count_transitions("摸鱼", osc_31_44), ("摸鱼", 0))
        self.assertEqual(self._count_transitions("犯困", osc_31_44), ("犯困", 0))

        # 3) 精力在 16 <-> 29 震荡（处于 犯困/休眠 15..30 死区）
        osc_16_29 = [((16.0 if i % 2 == 0 else 29.0), 80.0) for i in range(40)]
        self.assertEqual(self._count_transitions("犯困", osc_16_29), ("犯困", 0))
        self.assertEqual(self._count_transitions("休眠", osc_16_29), ("休眠", 0))

        # 4) 社交电量在 36 <-> 44 震荡（处于 活跃/摸鱼 35..45 死区，精力充足 80）
        osc_social_36_44 = [(80.0, (36.0 if i % 2 == 0 else 44.0)) for i in range(40)]
        self.assertEqual(self._count_transitions("活跃", osc_social_36_44), ("活跃", 0))
        self.assertEqual(self._count_transitions("摸鱼", osc_social_36_44), ("摸鱼", 0))

    def test_stepwise_downward_and_upward_transitions(self) -> None:
        sleep_hours = (1, 7)
        t0 = 1_700_000_000

        # 活跃 -> 摸鱼（energy <= 50 或 social <= 35）
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "活跃",
                energy=50.0,
                social_battery=80.0,
                local_hour=15,
                sleep_hours=sleep_hours,
                mode_since_ts=t0,
                now_ts=t0 + 60,
            ),
            ("摸鱼", True),
        )
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "活跃",
                energy=80.0,
                social_battery=35.0,
                local_hour=15,
                sleep_hours=sleep_hours,
                mode_since_ts=t0,
                now_ts=t0 + 60,
            ),
            ("摸鱼", True),
        )

        # 摸鱼 -> 犯困（energy <= 30），以及 摸鱼 -> 活跃（需同时满足 energy >= 60 且 social >= 45）
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "摸鱼",
                energy=30.0,
                social_battery=80.0,
                local_hour=15,
                sleep_hours=sleep_hours,
                mode_since_ts=t0,
                now_ts=t0 + 60,
            ),
            ("犯困", True),
        )
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "摸鱼",
                energy=62.0,
                social_battery=44.0,
                local_hour=15,
                sleep_hours=sleep_hours,
                mode_since_ts=t0,
                now_ts=t0 + 60,
            ),
            ("摸鱼", False),
        )
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "摸鱼",
                energy=60.0,
                social_battery=45.0,
                local_hour=15,
                sleep_hours=sleep_hours,
                mode_since_ts=t0,
                now_ts=t0 + 60,
            ),
            ("活跃", True),
        )

        # 犯困 -> 休眠（energy <= 15），犯困 -> 摸鱼（45 <= energy < 60 或 social < 45），犯困 -> 活跃（>=60 且 >=45）
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "犯困",
                energy=15.0,
                social_battery=80.0,
                local_hour=15,
                sleep_hours=sleep_hours,
                mode_since_ts=t0,
                now_ts=t0 + 60,
            ),
            ("休眠", True),
        )
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "犯困",
                energy=45.0,
                social_battery=80.0,
                local_hour=15,
                sleep_hours=sleep_hours,
                mode_since_ts=t0,
                now_ts=t0 + 60,
            ),
            ("摸鱼", True),
        )
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "犯困",
                energy=65.0,
                social_battery=50.0,
                local_hour=15,
                sleep_hours=sleep_hours,
                mode_since_ts=t0,
                now_ts=t0 + 60,
            ),
            ("活跃", True),
        )

    def test_rest_exit_requires_energy_and_min_rest_seconds_with_clock_and_sleep_guards(
        self,
    ) -> None:
        sleep_hours = (1, 7)
        entered_ts = 1_700_000_000

        # 1) 休眠时段硬优先：即使满精力满电量也强制进入/保持 休眠
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "活跃",
                energy=100.0,
                social_battery=100.0,
                local_hour=3,
                sleep_hours=sleep_hours,
                mode_since_ts=entered_ts,
                now_ts=entered_ts + 7200,
            ),
            ("休眠", True),
        )
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "休眠",
                energy=100.0,
                social_battery=100.0,
                local_hour=23,
                sleep_hours=(23, 7),
                mode_since_ts=entered_ts,
                now_ts=entered_ts + 7200,
            ),
            ("休眠", False),
        )

        # 2) 非休眠时段：energy >= 30 但未满 min_rest_seconds (1799s < 1800s) -> 保持休眠
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "休眠",
                energy=48.0,
                social_battery=80.0,
                local_hour=10,
                sleep_hours=sleep_hours,
                mode_since_ts=entered_ts,
                now_ts=entered_ts + HYSTERESIS_MIN_REST_SECONDS - 1,
            ),
            ("休眠", False),
        )

        # 3) 已满 min_rest_seconds 但 energy < 30 -> 保持休眠
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "休眠",
                energy=29.9,
                social_battery=80.0,
                local_hour=10,
                sleep_hours=sleep_hours,
                mode_since_ts=entered_ts,
                now_ts=entered_ts + HYSTERESIS_MIN_REST_SECONDS + 600,
            ),
            ("休眠", False),
        )

        # 4) 同时满足 energy >= 30 与 min_rest_seconds：按当前水位回落至 犯困 / 摸鱼 / 活跃
        wake_ts = entered_ts + HYSTERESIS_MIN_REST_SECONDS
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "休眠",
                energy=32.0,
                social_battery=80.0,
                local_hour=10,
                sleep_hours=sleep_hours,
                mode_since_ts=entered_ts,
                now_ts=wake_ts,
            ),
            ("犯困", True),
        )
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "休眠",
                energy=45.0,
                social_battery=80.0,
                local_hour=10,
                sleep_hours=sleep_hours,
                mode_since_ts=entered_ts,
                now_ts=wake_ts,
            ),
            ("摸鱼", True),
        )
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "休眠",
                energy=75.0,
                social_battery=30.0,
                local_hour=10,
                sleep_hours=sleep_hours,
                mode_since_ts=entered_ts,
                now_ts=wake_ts,
            ),
            ("摸鱼", True),
        )
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "休眠",
                energy=75.0,
                social_battery=60.0,
                local_hour=10,
                sleep_hours=sleep_hours,
                mode_since_ts=entered_ts,
                now_ts=wake_ts,
            ),
            ("活跃", True),
        )

        # 5) mode_since_ts == 0（历史迁移未知态）与 now_ts < mode_since_ts（时钟回拨）允许唤醒不卡死
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "休眠",
                energy=40.0,
                social_battery=80.0,
                local_hour=10,
                sleep_hours=sleep_hours,
                mode_since_ts=0,
                now_ts=entered_ts,
            ),
            ("摸鱼", True),
        )
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "休眠",
                energy=40.0,
                social_battery=80.0,
                local_hour=10,
                sleep_hours=sleep_hours,
                mode_since_ts=entered_ts,
                now_ts=entered_ts - 120,
            ),
            ("摸鱼", True),
        )

        # 6) 未知 current_mode 兜底回退至 _derive_activity_mode（保留旧单阈值函数兼容）
        legacy_expected = _derive_activity_mode(48.0, 80.0, 14, sleep_hours)
        self.assertEqual(legacy_expected, "摸鱼")
        self.assertEqual(
            derive_activity_mode_hysteresis(
                "未知历史档位",
                energy=48.0,
                social_battery=80.0,
                local_hour=14,
                sleep_hours=sleep_hours,
                mode_since_ts=entered_ts,
                now_ts=entered_ts + 60,
            ),
            (legacy_expected, True),
        )


class TestStateEngineDualScaleIntegration(unittest.TestCase):
    def _make_engine(
        self,
        tmp_dir: str,
        *,
        mode: str = "dual_scale",
        seed: int = 42,
    ) -> tuple[MemoryStore, StateEngine]:
        store = MemoryStore(Path(tmp_dir) / "memory.db")
        try:
            knobs = PresetKnobs(
                mood_baseline=60.0,
                mood_sensitivity=1.0,
                energy_drain_rate=1.0,
                energy_recover_rate=1.0,
                sleep_hours=(1, 7),
                owner_dm_leniency=0.8,
            )
            engine = StateEngine(
                store.db,
                knobs=knobs,
                rng=random.Random(seed),
                state_kernel_mode=mode,
            )
            return store, engine
        except Exception:
            store.close()
            raise

    def test_three_tier_fast_group_and_global_mood_windows(self) -> None:
        # 1) 私聊连发受全局 5 分钟快窗 MAX_FAST_WINDOW_MOOD_DELTA (<= 12.0) 约束
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                base_ts = 1_700_000_000
                st = engine.get_state()
                st.mood_slow = 60.0
                st.mood_fast = 0.0
                st.last_active_ts = base_ts
                st.updated_at = base_ts
                engine.save_state(st)

                for _ in range(8):
                    engine.observe_signal(
                        PhysicalSignal(
                            session_id="qq:dm:10001",
                            user_id="qq:user:10001",
                            text="哈哈太棒了好耶谢谢！！！" * 3,
                            now_ts=base_ts,
                            local_hour=14,
                            interest_hit_score=80.0,
                            is_reply_or_followup=True,
                            is_owner_dm=True,
                        )
                    )
                dm_after = engine.get_state()
                self.assertAlmostEqual(dm_after.mood_fast, MAX_FAST_WINDOW_MOOD_DELTA, places=6)
                self.assertAlmostEqual(dm_after.mood_slow, 60.0, places=6)
                self.assertAlmostEqual(dm_after.mood, 72.0, places=6)
            finally:
                store.close()

        # 2) 多群并发三层梯度：单群 20m <= 10.0，多群 5m 快窗 <= 12.0，跨 5m 后全局 20m <= 15.0
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                base_ts = 1_700_100_000
                st = engine.get_state()
                st.mood_slow = 60.0
                st.mood_fast = 0.0
                st.last_active_ts = base_ts
                st.updated_at = base_ts
                engine.save_state(st)

                # 群 A 刷屏：单群 20m 上限封顶在 10.0
                for _ in range(6):
                    engine.observe_signal(
                        PhysicalSignal(
                            session_id="qq:group:100001",
                            user_id="qq:user:20001",
                            text="哈哈太棒了好耶！！！" * 3,
                            now_ts=base_ts,
                            local_hour=14,
                            interest_hit_score=80.0,
                            is_reply_or_followup=True,
                        )
                    )
                after_group_a = engine.get_state()
                self.assertAlmostEqual(
                    after_group_a.mood_fast, MAX_GROUP_WINDOW_MOOD_DELTA, places=6
                )

                # 同一时刻群 B 并发刷屏：5m 全局快窗剩余仅 12.0 - 10.0 = 2.0
                for _ in range(4):
                    engine.observe_signal(
                        PhysicalSignal(
                            session_id="qq:group:100002",
                            user_id="qq:user:20002",
                            text="哈哈太棒了好耶！！！" * 3,
                            now_ts=base_ts,
                            local_hour=14,
                            interest_hit_score=80.0,
                            is_reply_or_followup=True,
                        )
                    )
                after_group_b_5m = engine.get_state()
                self.assertAlmostEqual(
                    after_group_b_5m.mood_fast, MAX_FAST_WINDOW_MOOD_DELTA, places=6
                )

                # 推进 301 秒后（5m 快窗过期，但仍在 20m 全局窗内）：全局 20m 窗剩余仅 15.0 - 12.0 = 3.0
                later_ts = base_ts + FAST_WINDOW_SECONDS + 1
                before_later = engine.advance_time(later_ts, local_hour=14, persist=True)
                fast_before_burst = before_later.mood_fast
                for _ in range(4):
                    engine.observe_signal(
                        PhysicalSignal(
                            session_id="qq:group:100003",
                            user_id="qq:user:20003",
                            text="哈哈太棒了好耶！！！" * 3,
                            now_ts=later_ts,
                            local_hour=14,
                            interest_hit_score=80.0,
                            is_reply_or_followup=True,
                        )
                    )
                after_20m_global = engine.get_state()
                expected_rem_20m = MAX_GLOBAL_WINDOW_MOOD_DELTA - MAX_FAST_WINDOW_MOOD_DELTA  # 3.0
                self.assertAlmostEqual(
                    after_20m_global.mood_fast - fast_before_burst,
                    expected_rem_20m,
                    places=6,
                )
            finally:
                store.close()

    def test_public_channel_mood_delta_damping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                base_ts = 1_700_200_000
                st = engine.get_state()
                st.mood_slow = 60.0
                st.mood_fast = 0.0
                st.last_active_ts = base_ts
                st.updated_at = base_ts
                engine.save_state(st)

                # 公域高激励信号单次最大不超过 +1.5
                after_pos = engine.observe_signal(
                    PhysicalSignal(
                        session_id="bilibili:thread:thread_pos_1",
                        user_id="bilibili:user:30001",
                        text="哈哈太棒了厉害好耶！！！" * 3,
                        now_ts=base_ts,
                        local_hour=15,
                        interest_hit_score=90.0,
                        is_reply_or_followup=True,
                        is_public_channel=True,
                    )
                )
                self.assertAlmostEqual(after_pos.mood_fast, PUBLIC_CHANNEL_MOOD_DELTA_CAP, places=6)

                # 公域高负向信号单次最小不低于 -1.5
                st = engine.get_state()
                st.mood_fast = 0.0
                engine.save_state(st)
                engine._fast_mood_window.clear()
                after_neg = engine.observe_signal(
                    PhysicalSignal(
                        session_id="bilibili:thread:thread_neg_1",
                        user_id="bilibili:user:30002",
                        text="难受崩溃破防烦死无语寄了",
                        now_ts=base_ts,
                        local_hour=15,
                        burst_count=6,
                        is_public_channel=True,
                    )
                )
                self.assertGreaterEqual(after_neg.mood_fast, -PUBLIC_CHANNEL_MOOD_DELTA_CAP)
                self.assertLess(after_neg.mood_fast, 0.0)
            finally:
                store.close()

    def test_feed_catnip_and_reflection_calibration_in_dual_scale(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                base_ts = 1_700_300_000
                st = engine.get_state()
                st.mood_slow = 58.0
                st.mood_fast = 2.0
                st.energy = 12.0
                st.social_battery = 15.0
                st.activity_mode = "休眠"
                st.activity_mode_since = base_ts - 600
                st.satiety = 40.0
                st.satiety_updated_at = base_ts
                st.last_active_ts = base_ts
                st.updated_at = base_ts
                engine.save_state(st)
                engine._low_battery_rest_until_ts = base_ts + 600

                # 1) 投喂仅叠加至 mood_fast 并派生 mood，不直接篡改 mood_slow
                feed_res = engine.feed(
                    "小鱼干",
                    satiety_delta=20.0,
                    mood_delta=4.5,
                    session_id="qq:dm:10001",
                    now_ts=base_ts,
                    local_hour=14,
                )
                self.assertTrue(feed_res.accepted)
                after_feed = engine.get_state()
                self.assertAlmostEqual(after_feed.mood_slow, 58.0, places=6)
                self.assertAlmostEqual(after_feed.mood_fast, 6.5, places=6)
                self.assertAlmostEqual(after_feed.mood, 64.5, places=6)

                # 2) 猫薄荷：mood_fast += 10 (钳制 [-20, 20])，不直接篡改 mood_slow，且强制唤醒至 活跃
                after_catnip = engine.boost_with_catnip(now_ts=base_ts)
                self.assertAlmostEqual(after_catnip.mood_slow, 58.0, places=6)
                self.assertAlmostEqual(after_catnip.mood_fast, 16.5, places=6)
                self.assertAlmostEqual(after_catnip.mood, 74.5, places=6)
                self.assertEqual(after_catnip.energy, 100.0)
                self.assertEqual(after_catnip.social_battery, 100.0)
                self.assertEqual(after_catnip.activity_mode, "活跃")
                self.assertEqual(after_catnip.activity_mode_since, base_ts)
                self.assertFalse(engine.is_in_rest_period(base_ts))

                # 3) 夜间反思校准仅更新 tomorrow_mood_bias / owner_signal_note / last_reflection_ts，
                #    不直接改写实时 mood_fast / mood_slow / updated_at，后续经过 6h 推进慢心境朝新 M_0 回归
                cal = engine.apply_reflection_calibration(
                    tomorrow_mood_shift=2,
                    owner_signal_note="最近状态挺放松",
                    now_ts=base_ts + 120,
                    signal_ttl_hours=24,
                )
                self.assertAlmostEqual(cal.tomorrow_mood_bias, 10.0, places=6)
                self.assertAlmostEqual(cal.mood_slow, 58.0, places=6)
                self.assertAlmostEqual(cal.mood_fast, 16.5, places=6)
                self.assertEqual(cal.updated_at, base_ts)

                advanced = engine.advance_time(base_ts + int(TAU_SLOW_SECONDS), local_hour=15)
                # M_0 = 60 + 10 = 70，经过 6h 后慢心境应显著向 70 抬升
                self.assertGreater(advanced.mood_slow, 65.0)
            finally:
                store.close()

    def test_interleaved_background_narrow_updates_never_overwrite_foreground_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                t0 = 1_700_400_000
                init = engine.get_state()
                init.mood_slow = 60.0
                init.mood_fast = 0.0
                init.energy = 80.0
                init.social_battery = 80.0
                init.activity_mode = "活跃"
                init.activity_mode_since = t0
                init.owner_signal_note = "已过期的旧线索"
                init.owner_signal_expires_ts = t0 + 30
                init.consecutive_ignored = 2
                init.last_active_ts = t0
                init.updated_at = t0
                engine.save_state(init)

                # 模拟后台任务在 t0 先读取了一份旧快照（此时还未完成异步 LLM 调用）
                stale_bg_snapshot = engine.get_state()
                self.assertAlmostEqual(stale_bg_snapshot.mood_fast, 0.0)

                # 前台在 t0 + 60 收到互动，实时改变了 mood_fast / energy / social_battery / updated_at
                fg_ts = t0 + 60
                fg_state = engine.observe_signal(
                    PhysicalSignal(
                        session_id="qq:group:100001",
                        user_id="qq:user:20001",
                        text="哈哈太棒了好耶！！！",
                        now_ts=fg_ts,
                        local_hour=14,
                        interest_hit_score=85.0,
                        is_reply_or_followup=True,
                        is_direct_call=True,
                    ),
                    engaged=True,
                )
                expected_fast = fg_state.mood_fast
                expected_slow = fg_state.mood_slow
                expected_mood = fg_state.mood
                expected_energy = fg_state.energy
                expected_social = fg_state.social_battery
                self.assertGreater(expected_fast, 2.0)
                self.assertLess(expected_energy, 80.0)

                # 随后后台各窄字段更新交错落库（时间戳甚至晚于 fg_ts）：
                bg_ts = fg_ts + 900
                # 1) merge_slots 触发过期 owner_signal_note 惰性清理 + synthesize_tone_cue(commit_last_cue=True)
                cue = engine.synthesize_tone_cue(
                    PhysicalSignal(
                        session_id="qq:dm:10001",
                        user_id="qq:user:10001",
                        text="嗯",
                        now_ts=bg_ts,
                        local_hour=14,
                        is_owner_dm=True,
                    ),
                    commit_last_cue=True,
                )
                self.assertTrue(bool(cue.cue_id))
                # 2) 主动分享评估与连续忽略计数窄更新
                engine.mark_proactive_evaluated(bg_ts)
                engine.increment_consecutive_ignored(bg_ts)
                self.assertEqual(engine.get_state().consecutive_ignored, 3)
                engine.reset_consecutive_ignored(bg_ts + 10)
                # 3) 夜间反思与漂移检查窄更新
                engine.mark_reflection_completed(bg_ts + 20)
                engine.mark_drift_check_completed(bg_ts + 30)
                engine.apply_reflection_calibration(
                    tomorrow_mood_shift=-1,
                    owner_signal_note="新的有效线索",
                    now_ts=bg_ts + 40,
                    signal_ttl_hours=12,
                )

                final = engine.get_state()
                # 前台实时数值水位与增量时钟 updated_at 必须零丢失、零被推进
                self.assertAlmostEqual(final.mood_fast, expected_fast, places=9)
                self.assertAlmostEqual(final.mood_slow, expected_slow, places=9)
                self.assertAlmostEqual(final.mood, expected_mood, places=9)
                self.assertAlmostEqual(final.energy, expected_energy, places=9)
                self.assertAlmostEqual(final.social_battery, expected_social, places=9)
                self.assertEqual(final.updated_at, fg_ts)
                self.assertEqual(final.last_active_ts, fg_ts)
                # 同时所有后台元数据列均已精确写入
                self.assertEqual(final.last_cue_id, cue.cue_id)
                self.assertEqual(final.consecutive_ignored, 0)
                self.assertEqual(final.last_proactive_ts, bg_ts)
                self.assertEqual(final.last_drift_check_ts, bg_ts + 30)
                self.assertEqual(final.last_reflection_ts, bg_ts + 40)
                self.assertAlmostEqual(final.tomorrow_mood_bias, -5.0, places=6)
                self.assertEqual(final.owner_signal_note, "新的有效线索")
            finally:
                store.close()

    def test_kernel_mode_hot_switch_and_sleep_gate_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._make_engine(td)
            try:
                t0 = 1_700_500_000
                # 非法模式赋值告警并保留当前模式
                with self.assertLogs("core.persona.state", level="WARNING"):
                    engine.state_kernel_mode = "unsupported_mode"
                self.assertEqual(engine.state_kernel_mode, "dual_scale")

                st = engine.get_state()
                st.mood_slow = 62.0
                st.mood_fast = -12.0
                st.energy = 14.0
                st.social_battery = 25.0
                st.last_active_ts = t0
                st.updated_at = t0
                engine.save_state(st)
                self.assertAlmostEqual(engine.get_state().mood, 50.0, places=6)

                # dual_scale 下进入 休眠 并记录 activity_mode_since = t0
                s_sleep = engine.advance_time(t0, local_hour=14)
                self.assertEqual(s_sleep.activity_mode, "休眠")
                self.assertEqual(s_sleep.activity_mode_since, t0)

                # 休眠/低精力下门禁语义保持：命令放行、主人私聊与直呼 low_energy_brief_reply、普通群压制、公域拦截
                cmd_gate = engine.evaluate_response_gate(
                    PhysicalSignal(
                        session_id="qq:group:100001",
                        user_id="qq:user:10001",
                        text="/状态",
                        now_ts=t0 + 10,
                        local_hour=14,
                        is_command=True,
                    )
                )
                self.assertTrue(cmd_gate.should_respond)
                self.assertTrue(cmd_gate.bypassed_for_command)

                owner_sleep_gate = engine.evaluate_response_gate(
                    PhysicalSignal(
                        session_id="qq:dm:10001",
                        user_id="qq:user:10001",
                        text="在吗",
                        now_ts=t0 + 10,
                        local_hour=14,
                        is_owner_dm=True,
                    )
                )
                self.assertTrue(owner_sleep_gate.should_respond)
                self.assertEqual(owner_sleep_gate.reason, "low_energy_brief_reply")

                pub_sleep_gate = engine.evaluate_response_gate(
                    PhysicalSignal(
                        session_id="bilibili:thread:t1",
                        user_id="bilibili:user:2001",
                        text="看看",
                        now_ts=t0 + 10,
                        local_hour=14,
                        is_public_channel=True,
                    )
                )
                self.assertFalse(pub_sleep_gate.should_respond)
                self.assertEqual(pub_sleep_gate.reason, "public_sleep_block")

                # 精力回升到 34 但仅过 600s (< 1800s min_rest_seconds)：dual_scale 迟滞保持 休眠
                st_recover = engine.get_state()
                st_recover.energy = 34.0
                st_recover.social_battery = 80.0
                engine.save_state(st_recover)
                still_resting = engine.advance_time(t0 + 600, local_hour=14)
                self.assertEqual(still_resting.activity_mode, "休眠")

                # 切到 legacy 模式：单阈值立即退出休眠至 犯困，且 save_state 同步 mood_slow=mood, mood_fast=0
                engine.state_kernel_mode = "legacy"
                legacy_state = engine.advance_time(t0 + 600, local_hour=14)
                self.assertEqual(legacy_state.activity_mode, "犯困")
                self.assertAlmostEqual(legacy_state.mood_slow, legacy_state.mood, places=9)
                self.assertAlmostEqual(legacy_state.mood_fast, 0.0, places=9)

                # 再切回 dual_scale：有效心境零跳变
                mood_before_switch_back = legacy_state.mood
                engine.state_kernel_mode = "dual_scale"
                switched_back = engine.advance_time(t0 + 600, local_hour=14)
                self.assertAlmostEqual(switched_back.mood, mood_before_switch_back, places=9)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
