"""核心生命周期离线事实、WakeProbe、2 态就绪门控与发送三态协议单元测试。"""

from __future__ import annotations

import asyncio
import re
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, cast

import tests  # noqa: F401
from core.lifecycle_wake import (
    DEFAULT_PLATFORM_DEBOUNCE_SECONDS,
    DEFAULT_WAKE_HINT_TTL_SECONDS,
    DEFAULT_WAKE_IO_SETTLE_SECONDS,
    DEFAULT_WAKE_PROBE_INTERVAL_SECONDS,
    LIFECYCLE_HEARTBEAT_STATE_KEY,
    LifecycleRuntimeState,
    SleepDetectionSource,
    SleepEpisode,
    SleepEpisodeCause,
    WakeProbe,
    clamp_wake_probe_interval,
    detect_os_sleep_wake,
    detect_shutdown_gap,
    format_wake_duration_hint,
    read_persisted_heartbeat,
)
from core.memory import MemoryStore
from core.protocol import (
    AdapterCapabilities,
    AdapterHostPort,
    ChannelAdapter,
    PlatformAdapter,
    SendOutcome,
    SendStatus,
)
from core.runtime_context import RuntimeContext

LIFECYCLE_WAKE_SRC = Path(__file__).resolve().parents[2] / "src" / "core" / "lifecycle_wake.py"


class _FakeClock:
    def __init__(self, initial: float) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class TestSleepEpisodeAndDetection(unittest.TestCase):
    def test_module_contains_no_concrete_platform_names_and_key_contract(self) -> None:
        source_text = LIFECYCLE_WAKE_SRC.read_text(encoding="utf-8").lower()
        self.assertIsNone(
            re.search(r"\b(?:qq|napcat|bilibili|bili|onebot)\b", source_text),
            "core/lifecycle_wake.py 严禁出现具体传输平台名",
        )
        self.assertEqual(LIFECYCLE_HEARTBEAT_STATE_KEY, "scheduler:lifecycle_heartbeat")
        self.assertNotIn("monotonic", LIFECYCLE_HEARTBEAT_STATE_KEY)

        state = LifecycleRuntimeState()
        payload = state.build_heartbeat_payload(now_ts=1_750_000_000)
        self.assertEqual(
            set(payload.keys()),
            {
                "last_alive_heartbeat_ts",
                "last_wake_ts",
                "last_sleep_cause",
                "last_sleep_duration_sec",
            },
        )
        self.assertTrue(all("monotonic" not in k for k in payload))

    def test_sleep_episode_frozen_and_duration(self) -> None:
        ep = SleepEpisode(
            start_ts=1000,
            end_ts=4600,
            cause=SleepEpisodeCause.OS_SLEEP,
            offline_gap_detected=True,
            detection_source=SleepDetectionSource.CLOCK_DRIFT,
        )
        self.assertEqual(ep.duration_sec, 3600)
        with self.assertRaises(FrozenInstanceError):
            cast(Any, ep).end_ts = 5000

        # 结束时间早于起始时间时 duration_sec 钳制为 0
        inverted = SleepEpisode(
            start_ts=5000,
            end_ts=4000,
            cause=SleepEpisodeCause.SHUTDOWN,
            offline_gap_detected=True,
            detection_source=SleepDetectionSource.STARTUP_HEARTBEAT,
        )
        self.assertEqual(inverted.duration_sec, 0)

    def test_detect_os_sleep_wake_dual_signal_priority_and_no_false_positives(self) -> None:
        # 1) 信号 A（CLOCK_DRIFT）优先：1 小时午休，单调钟暂停而墙钟前进 3645s
        nap_drift = detect_os_sleep_wake(
            last_wall_ts=1_750_000_000.0,
            now_wall_ts=1_750_003_645.0,
            last_mono_ts=100.0,
            now_mono_ts=145.0,
        )
        self.assertIsNotNone(nap_drift)
        assert nap_drift is not None
        self.assertEqual(nap_drift.cause, SleepEpisodeCause.OS_SLEEP)
        self.assertEqual(nap_drift.detection_source, SleepDetectionSource.CLOCK_DRIFT)
        self.assertTrue(nap_drift.offline_gap_detected)
        self.assertEqual(nap_drift.duration_sec, 3645)

        # 2) 信号 B（PROBE_GAP）兜底：单调钟与墙钟同进（Windows GetTickCount64）
        nap_probe_gap = detect_os_sleep_wake(
            last_wall_ts=1_750_000_000.0,
            now_wall_ts=1_750_003_645.0,
            last_mono_ts=100.0,
            now_mono_ts=3745.0,
        )
        self.assertIsNotNone(nap_probe_gap)
        assert nap_probe_gap is not None
        self.assertEqual(nap_probe_gap.cause, SleepEpisodeCause.OS_SLEEP)
        self.assertEqual(nap_probe_gap.detection_source, SleepDetectionSource.PROBE_GAP)
        self.assertEqual(nap_probe_gap.duration_sec, 3645)

        # 3) 8 小时过夜休眠（单调钟同进）稳定检出
        overnight = detect_os_sleep_wake(
            last_wall_ts=1_750_000_000.0,
            now_wall_ts=1_750_028_845.0,
            last_mono_ts=100.0,
            now_mono_ts=28945.0,
        )
        self.assertIsNotNone(overnight)
        assert overnight is not None
        self.assertEqual(overnight.detection_source, SleepDetectionSource.PROBE_GAP)
        self.assertEqual(overnight.duration_sec, 28845)

        # 4) 常规 45s 周期、普通异步长任务阻塞（180s）与低于阈值抖动（599s）绝不误判
        self.assertIsNone(detect_os_sleep_wake(1000.0, 1045.0, 10.0, 55.0))
        self.assertIsNone(detect_os_sleep_wake(1000.0, 1180.0, 10.0, 190.0))
        self.assertIsNone(detect_os_sleep_wake(1000.0, 1599.0, 10.0, 609.0))
        # 时钟回拨或非有限值返回 None
        self.assertIsNone(detect_os_sleep_wake(2000.0, 1500.0, 10.0, 55.0))
        self.assertIsNone(detect_os_sleep_wake(float("nan"), 2000.0, 10.0, 55.0))

    def test_detect_shutdown_gap_and_format_wake_duration_hint(self) -> None:
        self.assertIsNone(detect_shutdown_gap(0, 1_750_000_000))
        self.assertIsNone(detect_shutdown_gap(1_750_000_000, 1_750_000_599))

        shutdown_ep = detect_shutdown_gap(1_750_000_000, 1_750_028_800)
        self.assertIsNotNone(shutdown_ep)
        assert shutdown_ep is not None
        self.assertEqual(shutdown_ep.cause, SleepEpisodeCause.SHUTDOWN)
        self.assertEqual(shutdown_ep.detection_source, SleepDetectionSource.STARTUP_HEARTBEAT)
        self.assertEqual(shutdown_ep.duration_sec, 28800)
        self.assertEqual(format_wake_duration_hint(shutdown_ep), "刚睡了约 8 小时醒来")

        short_restart = SleepEpisode(
            start_ts=1000,
            end_ts=2799,
            cause=SleepEpisodeCause.SHUTDOWN,
            offline_gap_detected=True,
            detection_source=SleepDetectionSource.STARTUP_HEARTBEAT,
        )
        self.assertEqual(format_wake_duration_hint(short_restart), "")

        half_hour = SleepEpisode(
            start_ts=1000,
            end_ts=2800,
            cause=SleepEpisodeCause.OS_SLEEP,
            offline_gap_detected=True,
            detection_source=SleepDetectionSource.PROBE_GAP,
        )
        self.assertEqual(format_wake_duration_hint(half_hour), "刚小眯了一会儿醒来")

        one_hour_nap = SleepEpisode(
            start_ts=1000,
            end_ts=4600,
            cause=SleepEpisodeCause.OS_SLEEP,
            offline_gap_detected=True,
            detection_source=SleepDetectionSource.CLOCK_DRIFT,
        )
        self.assertEqual(format_wake_duration_hint(one_hour_nap), "刚小眯了约 1 小时醒来")


class TestLifecycleRuntimeStateAndWakeProbe(unittest.IsolatedAsyncioTestCase):
    def test_readiness_gate_scope_isolation_and_debounce(self) -> None:
        state = LifecycleRuntimeState()
        self.assertFalse(state.local_ready)
        self.assertFalse(state.is_background_ready(now_mono=100.0))
        self.assertFalse(state.is_background_ready(required_platform="alpha", now_mono=100.0))

        # 平台上线但本地未就绪：所有任务仍拦截
        state.on_platform_connection_change("Alpha", True, now_mono=100.0)
        self.assertFalse(state.is_platform_ready("alpha", now_mono=119.9))
        self.assertTrue(
            state.is_platform_ready(
                "alpha",
                now_mono=100.0 + DEFAULT_PLATFORM_DEBOUNCE_SECONDS,
            )
        )
        self.assertFalse(state.is_background_ready(required_platform="alpha", now_mono=130.0))

        # 重复 connected=True 不重置原有握手时间
        state.on_platform_connection_change("alpha", True, now_mono=115.0)
        self.assertTrue(state.is_platform_ready("alpha", now_mono=120.0))

        # 唤醒后重置 local_ready 并进入 30s 短稳定防抖
        ep = SleepEpisode(
            start_ts=1_750_000_000,
            end_ts=1_750_003_600,
            cause=SleepEpisodeCause.OS_SLEEP,
            offline_gap_detected=True,
            detection_source=SleepDetectionSource.CLOCK_DRIFT,
        )
        gen = state.advance_wake_generation(episode=ep, now_mono=200.0)
        self.assertEqual(gen, 1)
        self.assertFalse(state.local_ready)
        self.assertAlmostEqual(
            state.wake_io_settle_until_mono,
            200.0 + DEFAULT_WAKE_IO_SETTLE_SECONDS,
        )

        # 本地追赶完成；但平台 alpha 断线
        state.mark_local_ready()
        state.on_platform_connection_change("alpha", False)

        # 作用域隔离：
        # - 依赖 alpha 的任务因 alpha 断线被拦截
        self.assertFalse(state.is_background_ready(required_platform="alpha", now_mono=250.0))
        # - 无平台依赖任务仅受 30s 短防抖约束，229.9s 拦截，230.0s 放行，绝不被 alpha 断线阻塞
        self.assertFalse(state.is_background_ready(now_mono=229.9))
        self.assertTrue(state.is_background_ready(now_mono=230.0))

        # alpha 重新上线需稳定满 20s 防抖后才放行 alpha 任务
        state.on_platform_connection_change("alpha", True, now_mono=240.0)
        self.assertFalse(state.is_background_ready(required_platform="alpha", now_mono=259.5))
        self.assertTrue(state.is_background_ready(required_platform="alpha", now_mono=260.0))

    async def test_pre_dispatch_task_tracking_cancels_only_pre_dispatch_and_not_outbound(
        self,
    ) -> None:
        state = LifecycleRuntimeState()
        pre_dispatch_started = asyncio.Event()
        outbound_started = asyncio.Event()
        release_outbound = asyncio.Event()
        pre_dispatch_cancelled = False
        outbound_completed = False

        async def _pre_dispatch_worker() -> None:
            nonlocal pre_dispatch_cancelled
            with state.track_pre_dispatch_task():
                pre_dispatch_started.set()
                try:
                    await asyncio.sleep(10.0)
                except asyncio.CancelledError:
                    pre_dispatch_cancelled = True
                    raise

        async def _outbound_worker() -> None:
            nonlocal outbound_completed
            with state.track_pre_dispatch_task():
                await asyncio.sleep(0)
            # 已退出登记集进入外发阶段：严禁被强取消
            outbound_started.set()
            await release_outbound.wait()
            outbound_completed = True

        t_pre = asyncio.create_task(_pre_dispatch_worker())
        t_out = asyncio.create_task(_outbound_worker())
        await asyncio.wait_for(pre_dispatch_started.wait(), timeout=2.0)
        await asyncio.wait_for(outbound_started.wait(), timeout=2.0)

        cancelled_count = state.cancel_pre_dispatch_tasks()
        self.assertEqual(cancelled_count, 1)
        with self.assertRaises(asyncio.CancelledError):
            await t_pre
        self.assertTrue(pre_dispatch_cancelled)

        # 外发任务未被取消且正常完成
        self.assertFalse(t_out.cancelled())
        release_outbound.set()
        await asyncio.wait_for(t_out, timeout=2.0)
        self.assertTrue(outbound_completed)

    def test_one_shot_wake_hint_peek_consume_and_ttl(self) -> None:
        state = LifecycleRuntimeState()
        ep = SleepEpisode(
            start_ts=1_750_000_000,
            end_ts=1_750_025_200,
            cause=SleepEpisodeCause.SHUTDOWN,
            offline_gap_detected=True,
            detection_source=SleepDetectionSource.STARTUP_HEARTBEAT,
        )
        gen = state.advance_wake_generation(episode=ep, now_mono=100.0)

        # 只读 peek 不核销（模拟发送失败后保留至 TTL 到期）
        self.assertEqual(state.peek_wake_hint(now_mono=120.0), "刚睡了约 7 小时醒来")
        self.assertEqual(state.peek_wake_hint(now_mono=150.0), "刚睡了约 7 小时醒来")

        # 错误代次不核销
        self.assertFalse(state.consume_wake_hint(expected_generation=gen + 1))
        self.assertEqual(state.peek_wake_hint(now_mono=160.0), "刚睡了约 7 小时醒来")

        # 确认发送成功后核销一次
        self.assertTrue(state.consume_wake_hint(expected_generation=gen))
        self.assertEqual(state.peek_wake_hint(now_mono=161.0), "")
        self.assertFalse(state.consume_wake_hint(expected_generation=gen))

        # TTL 到期自动清空
        state.advance_wake_generation(episode=ep, now_mono=500.0)
        self.assertNotEqual(
            state.peek_wake_hint(now_mono=500.0 + DEFAULT_WAKE_HINT_TTL_SECONDS - 1.0),
            "",
        )
        self.assertEqual(
            state.peek_wake_hint(now_mono=500.0 + DEFAULT_WAKE_HINT_TTL_SECONDS),
            "",
        )

        # 短于 30 分钟的离线不触发苏醒体感并清理残留
        state.advance_wake_generation(episode=ep, now_mono=900.0)
        short_ep = SleepEpisode(
            start_ts=1_750_000_000,
            end_ts=1_750_000_900,
            cause=SleepEpisodeCause.OS_SLEEP,
            offline_gap_detected=True,
            detection_source=SleepDetectionSource.CLOCK_DRIFT,
        )
        state.advance_wake_generation(episode=short_ep, now_mono=950.0)
        self.assertEqual(state.peek_wake_hint(now_mono=960.0), "")

    def test_heartbeat_read_detect_persist_order_and_throttling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory.db")
            try:
                repo = store.scheduler_state
                old_ts = 1_750_000_000
                repo.save_state(
                    LIFECYCLE_HEARTBEAT_STATE_KEY,
                    {
                        "last_alive_heartbeat_ts": old_ts,
                        "last_wake_ts": 0,
                        "last_sleep_cause": "",
                        "last_sleep_duration_sec": 0,
                    },
                    now_ts=old_ts,
                )

                state = LifecycleRuntimeState()
                # 1) 先只读旧心跳，不得覆盖原值
                raw = read_persisted_heartbeat(repo)
                self.assertIsNotNone(raw)
                assert raw is not None
                self.assertEqual(raw["last_alive_heartbeat_ts"], old_ts)

                # 2) 判定跨关机离线事实并推进状态
                now_ts = old_ts + 9 * 3600
                ep = detect_shutdown_gap(raw["last_alive_heartbeat_ts"], now_ts)
                self.assertIsNotNone(ep)
                assert ep is not None
                state.advance_wake_generation(episode=ep, now_mono=50.0)

                # 3) 最后写回当前心跳并受 300s 节流保护
                self.assertTrue(state.persist_heartbeat(repo, now_ts=now_ts, force=True))
                self.assertFalse(state.persist_heartbeat(repo, now_ts=now_ts + 120))
                self.assertTrue(state.persist_heartbeat(repo, now_ts=now_ts + 300))

                saved = read_persisted_heartbeat(repo)
                self.assertIsNotNone(saved)
                assert saved is not None
                self.assertEqual(saved["last_alive_heartbeat_ts"], now_ts + 300)
                self.assertEqual(saved["last_wake_ts"], now_ts)
                self.assertEqual(saved["last_sleep_cause"], "shutdown")
                self.assertEqual(saved["last_sleep_duration_sec"], 9 * 3600)
            finally:
                store.close()

    async def test_wake_probe_interval_clamping_step_order_and_no_false_trigger(self) -> None:
        self.assertAlmostEqual(clamp_wake_probe_interval(10.0), 30.0)
        self.assertAlmostEqual(clamp_wake_probe_interval(120.0), 60.0)
        self.assertAlmostEqual(
            clamp_wake_probe_interval(float("nan")),
            DEFAULT_WAKE_PROBE_INTERVAL_SECONDS,
        )

        wall = _FakeClock(1_750_000_000.0)
        mono = _FakeClock(100.0)
        events: list[str] = []
        seen_episodes: list[SleepEpisode] = []

        async def _on_episode(ep: SleepEpisode) -> None:
            seen_episodes.append(ep)
            events.append(f"episode:{ep.detection_source.value}")

        def _on_heartbeat(ts: int) -> None:
            events.append(f"heartbeat:{ts}")

        probe = WakeProbe(
            on_sleep_episode=_on_episode,
            on_heartbeat=_on_heartbeat,
            interval_seconds=45.0,
            wall_clock=wall,
            mono_clock=mono,
        )

        # 普通异步长任务阻塞 180s：不触发 SleepEpisode，仅刷心跳
        wall.advance(180.0)
        mono.advance(180.0)
        self.assertIsNone(await probe.step())
        self.assertEqual(seen_episodes, [])
        self.assertEqual(events, [f"heartbeat:{int(wall.now)}"])

        # 模拟 1 小时午休（单调钟同进 -> PROBE_GAP），先回调 episode 再刷心跳并输出 detection_source 日志
        events.clear()
        wall.advance(3600.0)
        mono.advance(3600.0)
        with self.assertLogs("core.lifecycle_wake", level="INFO") as logs:
            ep = await probe.step()
        self.assertIsNotNone(ep)
        assert ep is not None
        self.assertEqual(ep.detection_source, SleepDetectionSource.PROBE_GAP)
        self.assertEqual(events, ["episode:probe_gap", f"heartbeat:{int(wall.now)}"])
        self.assertTrue(any("detection_source=probe_gap" in line for line in logs.output))

    async def test_runtime_context_composes_lifecycle_and_send_outcome_protocol(self) -> None:
        ctx = RuntimeContext()
        self.assertIsInstance(ctx.lifecycle, LifecycleRuntimeState)
        self.assertFalse(hasattr(ctx, "wake_generation"))
        self.assertFalse(hasattr(ctx, "adapter_ready_since"))

        class _MinimalPlatformAdapter(PlatformAdapter):
            platform_name = "demo"
            capabilities = AdapterCapabilities()

            def __init__(self, next_id: str | None) -> None:
                self.next_id = next_id

            async def send_text(
                self,
                *,
                target_id: str,
                text: str,
                is_private: bool,
                reply_message_id: Any = None,
            ) -> str | None:
                del target_id, text, is_private, reply_message_id
                return self.next_id

            async def send_image(
                self,
                *,
                target_id: str,
                image_path: Path,
                is_private: bool,
                at_user_ids: Any = (),
            ) -> str | None:
                del target_id, image_path, is_private, at_user_ids
                return self.next_id

            async def run_forever(self) -> None:
                return None

        ok_adapter = _MinimalPlatformAdapter("msg-1")
        fail_adapter = _MinimalPlatformAdapter(None)
        self.assertIsInstance(ok_adapter, ChannelAdapter)

        ok_text = await ok_adapter.send_text_with_outcome(target_id="1", text="hi", is_private=True)
        self.assertEqual(ok_text, SendOutcome(status=SendStatus.SENT, message_id="msg-1"))
        self.assertTrue(ok_text.sent)

        fail_text = await fail_adapter.send_text_with_outcome(
            target_id="1", text="hi", is_private=True
        )
        self.assertEqual(fail_text.status, SendStatus.FAILED)
        self.assertFalse(fail_text.sent)

        ok_img = await ok_adapter.send_image_with_outcome(
            target_id="1", image_path=Path("a.png"), is_private=False
        )
        self.assertEqual(ok_img, SendOutcome(status=SendStatus.SENT, message_id="msg-1"))

        fail_img = await fail_adapter.send_image_with_outcome(
            target_id="1", image_path=Path("a.png"), is_private=False
        )
        self.assertEqual(fail_img.status, SendStatus.FAILED)

        unconfirmed = SendOutcome(status=SendStatus.UNCONFIRMED, reason="echo_timeout")
        self.assertFalse(unconfirmed.sent)
        self.assertEqual(unconfirmed.status, SendStatus.UNCONFIRMED)

        # 旧式仅实现 send_text/send_image 的 ChannelAdapter 桩与 AdapterHostPort 仍保持兼容
        class _LegacyChannelStub:
            platform_name = "legacy"
            capabilities = AdapterCapabilities()

            async def send_text(self, **kwargs: Any) -> str | None:
                del kwargs
                return "1"

            async def send_image(self, **kwargs: Any) -> str | None:
                del kwargs
                return "1"

            async def fetch_quoted_message(self, **kwargs: Any) -> tuple[str, list[str]]:
                del kwargs
                return "", []

            async def run_forever(self) -> None:
                return None

            async def close(self) -> None:
                return None

        class _MinimalHost:
            def register_adapter(self, adapter: ChannelAdapter) -> None:
                del adapter

            async def handle_incoming(self, msg: Any, adapter: ChannelAdapter) -> None:
                del msg, adapter

        self.assertIsInstance(_LegacyChannelStub(), ChannelAdapter)
        self.assertIsInstance(_MinimalHost(), AdapterHostPort)


if __name__ == "__main__":
    unittest.main()
