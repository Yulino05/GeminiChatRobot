"""v0.6.2 Phase 2 最小风控纯函数 Reducer 与 RuntimeEvent 协议单元测试。"""

from __future__ import annotations

import ast
import re
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

import tests  # noqa: F401
from core.memory import MemoryStore, ScopeRuntimeState, make_risk_global_session_id
from core.protocol import (
    AdapterCapabilities,
    ChannelProfile,
    RuntimeEvent,
    RuntimeEventKind,
    SessionScope,
    derive_channel_profile,
)
from core.simulation import (
    DEFAULT_BREAKER_DURATION_SECONDS,
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_DAILY_QUOTA_LIMIT,
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    RiskConfig,
    reduce_risk_state,
)

_SIMULATION_DIR = Path(__file__).resolve().parents[2] / "src" / "core" / "simulation"
_FORBIDDEN_BILI_FIELD_RE = re.compile(r"\b(?:aid|cid|oid|rpid|root_rpid|parent_rpid)\b")


def _public_comment_profile(*, max_thread_turns: int | None = 2) -> ChannelProfile:
    caps = AdapterCapabilities(is_public_channel=True)
    scope = SessionScope(
        platform="bilibili",
        session_id="bilibili:thread:bili-msg-001",
        target_id="bili-msg-001",
        is_private=False,
        is_public_channel=True,
    )
    return derive_channel_profile(caps, scope, max_thread_turns=max_thread_turns)


def _qq_group_profile() -> ChannelProfile:
    caps = AdapterCapabilities(supports_proactive=True, is_public_channel=False)
    scope = SessionScope(
        platform="qq",
        session_id="qq:group:100001",
        target_id="100001",
        is_private=False,
        is_public_channel=False,
    )
    return derive_channel_profile(caps, scope)


class TestRiskReducer(unittest.TestCase):
    def test_default_risk_config_matches_baseline_parameters(self) -> None:
        cfg = RiskConfig()
        self.assertEqual(cfg.cooldown_seconds, 45)
        self.assertEqual(cfg.cooldown_seconds, DEFAULT_COOLDOWN_SECONDS)
        self.assertEqual(cfg.daily_quota_limit, 15)
        self.assertEqual(cfg.daily_quota_limit, DEFAULT_DAILY_QUOTA_LIMIT)
        self.assertEqual(cfg.max_consecutive_failures, 2)
        self.assertEqual(cfg.max_consecutive_failures, DEFAULT_MAX_CONSECUTIVE_FAILURES)
        self.assertEqual(cfg.breaker_duration_seconds, 21600)
        self.assertEqual(cfg.breaker_duration_seconds, DEFAULT_BREAKER_DURATION_SECONDS)
        self.assertIn("412", cfg.risk_error_codes)

        self.assertEqual(
            {item.value for item in RuntimeEventKind},
            {
                "publish_check",
                "publish_succeeded",
                "publish_failed",
                "risk_blocked",
                "manual_trip",
                "manual_reset",
            },
        )

    def test_regular_45s_cooldown_blocks_until_exact_expiry(self) -> None:
        cfg = RiskConfig()
        profile = _public_comment_profile(max_thread_turns=3)
        g0 = ScopeRuntimeState(session_id=make_risk_global_session_id("bilibili"))
        t0 = ScopeRuntimeState(session_id="bilibili:thread:bili-msg-001")
        base_ts = 1_700_000_000
        day = "2026-12-28"

        _, _, check0 = reduce_risk_state(
            g0,
            thread_state=t0,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
            config=cfg,
            now_wall_ts=base_ts,
            local_date=day,
        )
        self.assertTrue(check0.allowed)

        g1, t1, _ = reduce_risk_state(
            g0,
            thread_state=t0,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_SUCCEEDED),
            config=cfg,
            now_wall_ts=base_ts,
            local_date=day,
        )
        self.assertEqual(g1.cooldown_until_ts, base_ts + 45)
        self.assertEqual(g1.daily_quota_used, 1)
        self.assertEqual(g1.daily_quota_date, day)
        assert t1 is not None
        self.assertEqual(t1.thread_turns_used, 1)

        # 20s 后仍在 45s 冷却期内，剩余 25s
        _, _, check_during = reduce_risk_state(
            g1,
            thread_state=t1,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
            config=cfg,
            now_wall_ts=base_ts + 20,
            local_date=day,
        )
        self.assertFalse(check_during.allowed)
        self.assertEqual(check_during.reason, "global_cooldown")
        self.assertEqual(check_during.retry_after_seconds, 25)

        # 恰好满 45s 边界立即放行
        g_expired, _, check_after = reduce_risk_state(
            g1,
            thread_state=t1,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
            config=cfg,
            now_wall_ts=base_ts + 45,
            local_date=day,
        )
        self.assertTrue(check_after.allowed)
        self.assertEqual(check_after.retry_after_seconds, 0)
        self.assertEqual(g_expired.cooldown_until_ts, 0)

    def test_daily_quota_15_cap_and_local_date_midnight_reset(self) -> None:
        cfg = RiskConfig()
        profile = _public_comment_profile(max_thread_turns=None)
        state = ScopeRuntimeState(session_id=make_risk_global_session_id("bilibili"))
        base_ts = 1_700_010_000
        day1 = "2026-12-28"

        for i in range(15):
            now_ts = base_ts + i * 60
            state, _, check_dec = reduce_risk_state(
                state,
                profile=profile,
                event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
                config=cfg,
                now_wall_ts=now_ts,
                local_date=day1,
            )
            self.assertTrue(check_dec.allowed)
            state, _, _ = reduce_risk_state(
                state,
                profile=profile,
                event=RuntimeEvent(RuntimeEventKind.PUBLISH_SUCCEEDED),
                config=cfg,
                now_wall_ts=now_ts,
                local_date=day1,
            )

        self.assertEqual(state.daily_quota_used, 15)
        after_cooldown_ts = base_ts + 15 * 60

        # 同一本地日历日第 16 次检查触发日配额封顶
        _, _, cap_dec = reduce_risk_state(
            state,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
            config=cfg,
            now_wall_ts=after_cooldown_ts,
            local_date=day1,
        )
        self.assertFalse(cap_dec.allowed)
        self.assertEqual(cap_dec.reason, "daily_quota_cap")
        self.assertEqual(cap_dec.daily_quota_used, 15)
        self.assertEqual(cap_dec.daily_quota_remaining, 0)

        # 跨本地零点进入次日 YYYY-MM-DD：日配额自动归零放行
        day2 = "2026-12-29"
        next_day_state, _, next_day_dec = reduce_risk_state(
            state,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
            config=cfg,
            now_wall_ts=after_cooldown_ts + 10,
            local_date=day2,
        )
        self.assertTrue(next_day_dec.allowed)
        self.assertEqual(next_day_state.daily_quota_date, day2)
        self.assertEqual(next_day_state.daily_quota_used, 0)
        self.assertEqual(next_day_dec.daily_quota_remaining, 15)

        # 非法 local_date 与非法 now_wall_ts 严格拒绝
        for bad_date in ("", "1700000000", "2026/12/28", "2026-02-30"):
            with self.assertRaises(ValueError):
                reduce_risk_state(
                    state,
                    profile=profile,
                    event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
                    config=cfg,
                    now_wall_ts=after_cooldown_ts,
                    local_date=bad_date,
                )
        with self.assertRaises(TypeError):
            reduce_risk_state(
                state,
                profile=profile,
                event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
                config=cfg,
                now_wall_ts=True,
                local_date=day1,
            )

    def test_two_consecutive_failures_trip_6h_breaker_and_expiry_resets_counter(self) -> None:
        cfg = RiskConfig()
        profile = _public_comment_profile(max_thread_turns=2)
        g0 = ScopeRuntimeState(session_id=make_risk_global_session_id("bilibili"))
        t0 = ScopeRuntimeState(session_id="bilibili:thread:bili-msg-002")
        day = "2026-12-28"

        # 第 1 次普通失败：累计 1，尚未熔断，也不消耗单楼轮次或日配额
        g1, t1, dec1 = reduce_risk_state(
            g0,
            thread_state=t0,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_FAILED, reason="network_error"),
            config=cfg,
            now_wall_ts=1_000,
            local_date=day,
        )
        self.assertEqual(g1.consecutive_failures, 1)
        self.assertEqual(g1.breaker_open_until_ts, 0)
        self.assertEqual(g1.daily_quota_used, 0)
        assert t1 is not None
        self.assertEqual(t1.thread_turns_used, 0)
        self.assertTrue(dec1.allowed)
        self.assertFalse(dec1.breaker_open)

        # 中间若成功一次，连续失败清零
        g_recovered, _, _ = reduce_risk_state(
            g1,
            thread_state=t1,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_SUCCEEDED),
            config=cfg,
            now_wall_ts=1_010,
            local_date=day,
        )
        self.assertEqual(g_recovered.consecutive_failures, 0)

        # 连续 2 次普通失败触发 6 小时（21600s）熔断
        g_fail_a, _, _ = reduce_risk_state(
            g_recovered,
            thread_state=t1,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_FAILED, reason="network_error"),
            config=cfg,
            now_wall_ts=2_000,
            local_date=day,
        )
        g_fail_b, _, dec_trip = reduce_risk_state(
            g_fail_a,
            thread_state=t1,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_FAILED, reason="network_error"),
            config=cfg,
            now_wall_ts=2_020,
            local_date=day,
        )
        self.assertEqual(g_fail_b.consecutive_failures, 2)
        self.assertEqual(g_fail_b.breaker_open_until_ts, 2_020 + 21_600)
        self.assertFalse(dec_trip.allowed)
        self.assertTrue(dec_trip.breaker_open)
        self.assertEqual(dec_trip.reason, "breaker_open")
        self.assertEqual(dec_trip.breaker_remaining_seconds, 21_600)

        # 6 小时熔断期满后自动恢复，且后续首次单次失败不会立即误熔断
        g_after_6h, _, dec_after_6h = reduce_risk_state(
            g_fail_b,
            thread_state=t1,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
            config=cfg,
            now_wall_ts=2_020 + 21_600,
            local_date=day,
        )
        self.assertTrue(dec_after_6h.allowed)
        self.assertEqual(g_after_6h.breaker_open_until_ts, 0)
        self.assertEqual(g_after_6h.consecutive_failures, 0)

        g_single_fail, _, dec_single_fail = reduce_risk_state(
            g_fail_b,
            thread_state=t1,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_FAILED, reason="timeout"),
            config=cfg,
            now_wall_ts=2_020 + 21_605,
            local_date=day,
        )
        self.assertEqual(g_single_fail.consecutive_failures, 1)
        self.assertEqual(g_single_fail.breaker_open_until_ts, 0)
        self.assertTrue(dec_single_fail.allowed)

    def test_412_risk_blocked_trips_immediately_and_persists_across_simulated_restart(self) -> None:
        cfg = RiskConfig(risk_error_codes=frozenset({"412", "-352"}))
        profile = _public_comment_profile(max_thread_turns=2)
        global_sid = make_risk_global_session_id("bilibili")
        thread_sid = "bilibili:thread:bili-msg-412"
        trip_ts = 1_700_050_000
        day = "2026-12-28"

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "memory.db"

            # 进程 1：命中 412 高危风控码立即触发 6h 熔断并落盘
            store1 = MemoryStore(db_path)
            try:
                g0, t0 = store1.runtime_state.get_risk_states(global_sid, thread_sid)
                g_tripped, t_tripped, dec_tripped = reduce_risk_state(
                    g0,
                    thread_state=t0,
                    profile=profile,
                    event=RuntimeEvent(
                        RuntimeEventKind.RISK_BLOCKED,
                        error_code="412",
                        reason="http_412",
                    ),
                    config=cfg,
                    now_wall_ts=trip_ts,
                    local_date=day,
                )
                self.assertFalse(dec_tripped.allowed)
                self.assertTrue(dec_tripped.breaker_open)
                self.assertEqual(g_tripped.breaker_open_until_ts, trip_ts + 21_600)
                self.assertEqual(g_tripped.last_trip_reason, "http_412")
                store1.runtime_state.save_risk_states(g_tripped, t_tripped)
            finally:
                store1.close()

            # 进程 2（模拟重启）：重新从 SQLite 加载持久化运行态，熔断期内依然拦截
            store2 = MemoryStore(db_path)
            try:
                reloaded_g, reloaded_t = store2.runtime_state.get_risk_states(
                    global_sid,
                    thread_sid,
                )
                _, _, dec_after_restart = reduce_risk_state(
                    reloaded_g,
                    thread_state=reloaded_t,
                    profile=profile,
                    event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
                    config=cfg,
                    now_wall_ts=trip_ts + 3_600,
                    local_date=day,
                )
                self.assertFalse(dec_after_restart.allowed)
                self.assertTrue(dec_after_restart.breaker_open)
                self.assertEqual(dec_after_restart.reason, "breaker_open")
                self.assertEqual(dec_after_restart.breaker_remaining_seconds, 18_000)
            finally:
                store2.close()

        # PUBLISH_FAILED 携带 risk_error_codes 中的错误码时同样在首次失败即触发 6h 熔断
        g_pf, _, dec_pf = reduce_risk_state(
            ScopeRuntimeState(session_id=global_sid),
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_FAILED, error_code="-352"),
            config=cfg,
            now_wall_ts=trip_ts,
            local_date=day,
        )
        self.assertFalse(dec_pf.allowed)
        self.assertEqual(g_pf.breaker_open_until_ts, trip_ts + 21_600)

    def test_thread_turn_cap_isolates_single_thread_without_blocking_other_threads(self) -> None:
        cfg = RiskConfig()
        profile = _public_comment_profile(max_thread_turns=2)
        g_state = ScopeRuntimeState(session_id=make_risk_global_session_id("bilibili"))
        thread_a = ScopeRuntimeState(session_id="bilibili:thread:thread-a")
        thread_b = ScopeRuntimeState(session_id="bilibili:thread:thread-b")
        base_ts = 1_700_100_000
        day = "2026-12-28"

        # 自主主评论建楼（count_thread_turn=False）：扣全局日配额与冷却，单楼回复轮次保持 0
        g_state, thread_a_after_main, _ = reduce_risk_state(
            g_state,
            thread_state=thread_a,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_SUCCEEDED, count_thread_turn=False),
            config=cfg,
            now_wall_ts=base_ts,
            local_date=day,
        )
        assert thread_a_after_main is not None
        self.assertEqual(g_state.daily_quota_used, 1)
        self.assertEqual(thread_a_after_main.thread_turns_used, 0)
        thread_a = thread_a_after_main

        # 楼层 A 连续完成 2 次回复，达到 max_thread_turns=2
        for step in (1, 2):
            g_state, next_a, _ = reduce_risk_state(
                g_state,
                thread_state=thread_a,
                profile=profile,
                event=RuntimeEvent(RuntimeEventKind.PUBLISH_SUCCEEDED),
                config=cfg,
                now_wall_ts=base_ts + step * 60,
                local_date=day,
            )
            assert next_a is not None
            thread_a = next_a
        self.assertEqual(thread_a.thread_turns_used, 2)

        # 冷却结束后再次检查楼层 A -> 命中单楼止损 thread_turn_cap
        check_ts = base_ts + 200
        _, _, dec_a = reduce_risk_state(
            g_state,
            thread_state=thread_a,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
            config=cfg,
            now_wall_ts=check_ts,
            local_date=day,
        )
        self.assertFalse(dec_a.allowed)
        self.assertEqual(dec_a.reason, "thread_turn_cap")
        self.assertEqual(dec_a.thread_turns_used, 2)

        # 同一全局态下检查另一楼层 B -> 完全不受楼层 A 止损影响，正常放行
        _, _, dec_b = reduce_risk_state(
            g_state,
            thread_state=thread_b,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
            config=cfg,
            now_wall_ts=check_ts,
            local_date=day,
        )
        self.assertTrue(dec_b.allowed)

        # 非 PUBLIC_COMMENT 画像（如 QQ 群聊）不触发公域单楼轮次拦截
        _, _, dec_qq = reduce_risk_state(
            ScopeRuntimeState(session_id=make_risk_global_session_id("qq")),
            thread_state=ScopeRuntimeState(session_id="qq:group:100001", thread_turns_used=99),
            profile=_qq_group_profile(),
            event=RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
            config=cfg,
            now_wall_ts=check_ts,
            local_date=day,
        )
        self.assertTrue(dec_qq.allowed)

    def test_manual_trip_and_manual_reset_preserve_daily_quota(self) -> None:
        cfg = RiskConfig()
        profile = _public_comment_profile(max_thread_turns=2)
        day = "2026-12-28"
        g_initial = ScopeRuntimeState(
            session_id=make_risk_global_session_id("bilibili"),
            daily_quota_date=day,
            daily_quota_used=4,
            updated_at=1_700_200_000,
        )

        # /b站只读 -> MANUAL_TRIP
        g_tripped, _, dec_trip = reduce_risk_state(
            g_initial,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.MANUAL_TRIP, reason="manual_readonly"),
            config=cfg,
            now_wall_ts=1_700_200_100,
            local_date=day,
        )
        self.assertFalse(dec_trip.allowed)
        self.assertTrue(dec_trip.breaker_open)
        self.assertEqual(g_tripped.breaker_open_until_ts, 1_700_200_100 + 21_600)
        self.assertEqual(g_tripped.last_trip_reason, "manual_readonly")
        self.assertEqual(g_tripped.daily_quota_used, 4)

        # /b站恢复 -> MANUAL_RESET：解除熔断与连续失败，但保留当日已用配额
        g_reset, _, dec_reset = reduce_risk_state(
            g_tripped,
            profile=profile,
            event=RuntimeEvent(RuntimeEventKind.MANUAL_RESET),
            config=cfg,
            now_wall_ts=1_700_200_500,
            local_date=day,
        )
        self.assertTrue(dec_reset.allowed)
        self.assertFalse(dec_reset.breaker_open)
        self.assertEqual(g_reset.breaker_open_until_ts, 0)
        self.assertEqual(g_reset.consecutive_failures, 0)
        self.assertEqual(g_reset.last_trip_reason, "")
        self.assertEqual(g_reset.daily_quota_used, 4)

    def test_pure_function_does_not_mutate_inputs_and_simulation_has_strict_imports(self) -> None:
        cfg = RiskConfig()
        profile = _public_comment_profile(max_thread_turns=3)
        g_in = ScopeRuntimeState(
            session_id=make_risk_global_session_id("bilibili"),
            cooldown_until_ts=1_700_300_010,
            consecutive_failures=1,
            daily_quota_date="2026-12-28",
            daily_quota_used=2,
            updated_at=1_700_300_000,
        )
        t_in = ScopeRuntimeState(
            session_id="bilibili:thread:pure-check",
            thread_turns_used=1,
            updated_at=1_700_300_000,
        )
        g_snapshot = asdict(g_in)
        t_snapshot = asdict(t_in)

        for ev in (
            RuntimeEvent(RuntimeEventKind.PUBLISH_CHECK),
            RuntimeEvent(RuntimeEventKind.PUBLISH_SUCCEEDED),
            RuntimeEvent(RuntimeEventKind.PUBLISH_FAILED, reason="net"),
            RuntimeEvent(RuntimeEventKind.RISK_BLOCKED, error_code="412"),
            RuntimeEvent(RuntimeEventKind.MANUAL_TRIP),
            RuntimeEvent(RuntimeEventKind.MANUAL_RESET),
        ):
            reduce_risk_state(
                g_in,
                thread_state=t_in,
                profile=profile,
                event=ev,
                config=cfg,
                now_wall_ts=1_700_300_100,
                local_date="2026-12-28",
            )
            self.assertEqual(asdict(g_in), g_snapshot)
            self.assertEqual(asdict(t_in), t_snapshot)

        # AST 守卫：core/simulation/ 无 adapters/integrations/random 导入及平台原生字段名；
        # 除使用单调时钟默认参数的 attention.py 外，其余纯归约模块严禁导入隐式时钟 time。
        py_files = sorted(_SIMULATION_DIR.glob("*.py"))
        self.assertGreaterEqual(len(py_files), 2)
        for path in py_files:
            source = path.read_text(encoding="utf-8")
            self.assertIsNone(
                _FORBIDDEN_BILI_FIELD_RE.search(source),
                f"{path.name} 不得出现 B 站原生字段标识符",
            )
            forbidden_clock_or_rng = (
                {"random"} if path.name == "attention.py" else {"time", "random"}
            )
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    imported = [node.module or ""]
                else:
                    continue
                for mod in imported:
                    self.assertFalse(
                        mod == "adapters" or mod.startswith("adapters."),
                        f"{path.name} 严禁导入 adapters: {mod}",
                    )
                    self.assertFalse(
                        mod == "integrations" or mod.startswith("integrations."),
                        f"{path.name} 严禁导入 integrations: {mod}",
                    )
                    self.assertNotIn(
                        mod,
                        forbidden_clock_or_rng,
                        f"{path.name} 纯函数内核不得导入非确定性/隐式时钟模块: {mod}",
                    )


if __name__ == "__main__":
    unittest.main()
