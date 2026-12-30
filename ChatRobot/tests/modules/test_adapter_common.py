"""v0.5.0 Track B Phase 0 单元测试：adapters/common/ 跨平台通用外设基础设施（100% 离线）。"""

from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

import httpx

import tests  # noqa: F401
from adapters.common import (
    CircuitBreaker,
    PollingRunner,
    ProcessedEventStore,
    RateLimitConfig,
    SlidingWindowRateLimiter,
    sanitize_reply_text,
)
from integrations.common import (
    JsonCredentialStore,
    ReadOnlyAccessError,
    ReadOnlyRateLimitConfig,
    ReadOnlyRequestExecutor,
)


class TestAdapterCommon(unittest.IsolatedAsyncioTestCase):
    def test_adapters_common_is_100_percent_platform_agnostic(self) -> None:
        src_root = Path(__file__).resolve().parents[2] / "src"
        common_dirs = (src_root / "adapters" / "common", src_root / "integrations" / "common")
        forbidden_tokens = ("bilibili", "bili_", "SESSDATA", "bili_jct", "napcat", "rpid")
        py_files = [p for d in common_dirs for p in d.glob("*.py")]
        self.assertGreaterEqual(len(py_files), 6)
        for py_file in py_files:
            content = py_file.read_text(encoding="utf-8")
            for tok in forbidden_tokens:
                self.assertNotIn(
                    tok,
                    content,
                    f"{py_file.relative_to(src_root)} 严禁包含平台专属字段/标识: {tok}",
                )

    def test_json_credential_store_atomic_rw_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cred_path = Path(td) / "sub" / "demo_credentials.json"
            store = JsonCredentialStore(cred_path)
            self.assertFalse(store.exists())
            self.assertIsNone(store.load())
            self.assertTrue(store.is_expired())

            store.save({"token": "abc123", "expires_at": 1_800_000_000})
            self.assertTrue(store.exists())
            loaded = store.load()
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded["token"], "abc123")
            self.assertFalse(store.is_expired(loaded, now_ts=1_799_000_000))
            self.assertTrue(store.is_expired(loaded, now_ts=1_799_999_950, leeway_seconds=60))
            self.assertTrue(store.is_expired(loaded, now_ts=1_800_000_001))

            self.assertTrue(store.clear())
            self.assertFalse(store.exists())

    def test_sliding_window_rate_limiter_all_dimensions(self) -> None:
        limiter = SlidingWindowRateLimiter(
            RateLimitConfig(
                min_global_interval_seconds=45.0,
                max_per_hour=3,
                max_per_day=5,
                per_user_cooldown_seconds=600.0,
                per_user_max_per_day=2,
                per_target_max_per_day=2,
                per_thread_max_total=1,
            )
        )
        t0 = 1_700_000_000.0

        # 第 1 次放行
        d1 = limiter.check(user_id="u1", target_id="t1", thread_id="th1", now_ts=t0)
        self.assertTrue(d1.allowed)
        limiter.record(user_id="u1", target_id="t1", thread_id="th1", now_ts=t0)

        # 全局最小间隔拦截
        d_interval = limiter.check(user_id="u2", target_id="t2", thread_id="th2", now_ts=t0 + 20)
        self.assertFalse(d_interval.allowed)
        self.assertEqual(d_interval.reason, "global_min_interval")

        # 单楼层上限拦截
        d_thread = limiter.check(user_id="u2", target_id="t2", thread_id="th1", now_ts=t0 + 60)
        self.assertFalse(d_thread.allowed)
        self.assertEqual(d_thread.reason, "per_thread_cap")

        # 单用户冷却拦截
        d_user_cd = limiter.check(user_id="u1", target_id="t2", thread_id="th2", now_ts=t0 + 120)
        self.assertFalse(d_user_cd.allowed)
        self.assertEqual(d_user_cd.reason, "per_user_cooldown")

        # 换用户继续发第 2、3 次，达到小时上限 3
        d_second = limiter.check(user_id="u2", target_id="t1", thread_id="th2", now_ts=t0 + 100)
        self.assertTrue(d_second.allowed)
        limiter.record(user_id="u2", target_id="t1", thread_id="th2", now_ts=t0 + 100)
        # 此时 target t1 已达单目标日上限 2
        d_target = limiter.check(user_id="u3", target_id="t1", thread_id="th3", now_ts=t0 + 200)
        self.assertFalse(d_target.allowed)
        self.assertEqual(d_target.reason, "per_target_day_cap")

        d_third = limiter.check(user_id="u3", target_id="t2", thread_id="th3", now_ts=t0 + 200)
        self.assertTrue(d_third.allowed)
        limiter.record(user_id="u3", target_id="t2", thread_id="th3", now_ts=t0 + 200)
        # 第 4 次触发小时封顶
        d_hour = limiter.check(user_id="u4", target_id="t3", thread_id="th4", now_ts=t0 + 300)
        self.assertFalse(d_hour.allowed)
        self.assertEqual(d_hour.reason, "global_hour_cap")

    def test_circuit_breaker_error_codes_and_consecutive_failures(self) -> None:
        cb = CircuitBreaker(
            cooldown_seconds=3600.0,
            max_consecutive_failures=2,
            trip_error_codes=(412, -352),
        )
        t0 = 1_700_000_000.0
        self.assertFalse(cb.is_open(t0))

        # 单次普通失败未达阈值，不熔断
        self.assertFalse(cb.record_failure(error_code=500, reason="temp", now_ts=t0))
        self.assertFalse(cb.is_open(t0 + 1))

        # 第 2 次连续失败触发熔断
        self.assertTrue(cb.record_failure(error_code=500, reason="temp2", now_ts=t0 + 2))
        self.assertTrue(cb.is_open(t0 + 100))
        self.assertGreater(cb.remaining_seconds(t0 + 100), 3400.0)

        # 冷却结束后自动恢复
        self.assertFalse(cb.is_open(t0 + 3605))

        # 命中高危风控码立即熔断（无需连续 2 次）
        self.assertTrue(cb.record_failure(error_code=-352, reason="risk", now_ts=t0 + 4000))
        self.assertTrue(cb.is_open(t0 + 4010))

    def test_processed_event_store_persists_across_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "processed.json"
            s1 = ProcessedEventStore(store_path, max_entries=100)
            self.assertFalse(s1.contains("demo", "evt_001"))
            self.assertTrue(s1.mark_processed("demo", "evt_001", now_ts=1_700_000_001))
            self.assertFalse(s1.mark_processed("demo", "evt_001", now_ts=1_700_000_002))
            self.assertEqual(s1.count("demo"), 1)

            # 模拟进程重启后重新加载
            s2 = ProcessedEventStore(store_path, max_entries=100)
            self.assertTrue(s2.contains("demo", "evt_001"))
            self.assertFalse(s2.contains("demo", "evt_002"))

    def test_sanitize_reply_text_strips_markdown_urls_and_truncates(self) -> None:
        raw = (
            "## 标题\n"
            "**加粗内容** 和 *斜体* 以及 `代码`，详见 [这里](https://example.com/a) "
            "或直接访问 https://evil.test/qr?x=1 。"
        )
        cleaned = sanitize_reply_text(raw, max_chars=180, strip_urls=True)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("`", cleaned)
        self.assertNotIn("##", cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertIn("加粗内容", cleaned)
        self.assertIn("这里", cleaned)

        short = sanitize_reply_text("这是一段很长很长的话" * 20, max_chars=20)
        self.assertLessEqual(len(short), 20)
        self.assertTrue(short.endswith("…"))

    async def test_polling_runner_sleep_silence_and_error_backoff(self) -> None:
        calls = 0
        fail_mode = False

        async def _poll() -> None:
            nonlocal calls
            calls += 1
            if fail_mode:
                raise RuntimeError("mock poll error")

        runner = PollingRunner(
            poll_fn=_poll,
            min_interval_seconds=60.0,
            max_interval_seconds=60.0,
            sleep_hours=(1, 8),
            max_backoff_seconds=300.0,
            rng=random.Random(1),
        )

        # 休眠时段（03:00）静默跳过
        self.assertFalse(await runner.run_once(local_hour=3))
        self.assertEqual(calls, 0)
        self.assertEqual(runner.skipped_sleep_polls, 1)

        # 清醒时段（14:00）正常执行
        self.assertTrue(await runner.run_once(local_hour=14))
        self.assertEqual(calls, 1)
        self.assertEqual(runner.compute_next_delay(), 60.0)

        # 异常退避指数增长并封顶
        fail_mode = True
        self.assertFalse(await runner.run_once(local_hour=14))
        self.assertEqual(runner.compute_next_delay(), 120.0)
        self.assertFalse(await runner.run_once(local_hour=14))
        self.assertEqual(runner.compute_next_delay(), 240.0)
        self.assertFalse(await runner.run_once(local_hour=14))
        self.assertEqual(runner.compute_next_delay(), 300.0)

        # 恢复成功后归零退避
        fail_mode = False
        self.assertTrue(await runner.run_once(local_hour=14))
        self.assertEqual(runner.consecutive_errors, 0)
        self.assertEqual(runner.compute_next_delay(), 60.0)

    async def test_readonly_executor_network_failure_retries_without_counting_risk(self) -> None:
        attempts = 0

        async def _no_sleep(_: float) -> None:
            return None

        async def _request() -> httpx.Response:
            nonlocal attempts
            attempts += 1
            raise httpx.ConnectError(
                "offline", request=httpx.Request("GET", "https://example.test")
            )

        executor = ReadOnlyRequestExecutor(
            config=ReadOnlyRateLimitConfig(
                min_interval_seconds=0,
                max_requests=100,
                max_retries=1,
                initial_backoff_seconds=0,
                max_backoff_seconds=0,
                risk_failure_threshold=3,
                circuit_cooldown_seconds=120,
            ),
            sleep=_no_sleep,
        )
        with self.assertRaises(ReadOnlyAccessError) as ctx:
            await executor.execute(_request, operation="test_network")
        self.assertEqual(ctx.exception.category, "network_error")
        self.assertEqual(ctx.exception.attempts, 2)
        self.assertEqual(attempts, 2)
        self.assertEqual(executor.breaker.state_summary()["risk_failures"], 0)


if __name__ == "__main__":
    unittest.main()
