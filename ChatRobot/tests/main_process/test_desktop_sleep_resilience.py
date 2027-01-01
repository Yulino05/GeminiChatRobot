"""v0.7.4.1 桌面常态关机与休眠韧性端到端离线集成验证（真实临时 SQLite + StubAdapter）。

完整覆盖计划书 §5.1 全部 6 大验收场景：
1. 45s 独立 WakeProbe（与 learning_tick_seconds=7200 解耦）：1h 午休（Windows 单调钟同进 -> PROBE_GAP）
   与 8h 过夜休眠（CLOCK_DRIFT）检出，以及普通异步长任务 / 短抖动零误判；
2. 跨关机重启严守「先读旧心跳 → 判定 SleepEpisode → 离线追赶分段精力满值与苏醒体感 → 最后写回心跳」；
3. 2 态 Readiness Gate 按依赖作用域隔离：QQ 断线仅阻塞 QQ 主动分享，不阻塞无平台依赖的后台任务；
   QQ 握手稳定满 20s 防抖后自动放行；无实时适配器时不死锁；
4. 未外发取消与外发保护：在途 LLM 生成跨唤醒立即取消、释放 TokenBudget 预占、抑制过时回复/兜底/告警；
   已进入外发阶段的 send_text_with_outcome 与 outbound_intents 严禁被强取消；未跨唤醒的慢回复正常送达；
5. 结构化失败出口与发送三态：LLM 失败走纯瞬态发送，物理绕过 assistant 记忆、情绪、拆泡、表情包、计数与冷却；
   SENT（含无 message_id）正常写记忆并核销一次 wake_hint；FAILED / UNCONFIRMED 均不写记忆并记 WARNING，
   且 UNCONFIRMED 严禁自动重发；
6. 前缀缓存 SHA-256 零变化、公域零苏醒体感注入、组合根连接回调接线与旧补丁彻底退役校验。
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

import tests  # noqa: F401
from core.brain import BotBrain
from core.config import Settings
from core.learning_scheduler import LearningScheduler
from core.lifecycle_wake import (
    LIFECYCLE_HEARTBEAT_STATE_KEY,
    SleepDetectionSource,
    SleepEpisode,
    SleepEpisodeCause,
    read_persisted_heartbeat,
)
from core.llm_providers import (
    LLMRequest,
    LLMResponse,
    ProviderCapabilities,
    ProviderError,
    ProviderRouter,
)
from core.memory import MemoryStore
from core.protocol import (
    AdapterCapabilities,
    IncomingMessage,
    SendOutcome,
    SendStatus,
)
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    StubChannelAdapter,
    clear_readonly_tree,
    seal_fixture_instance,
)


class _FakeClock:
    def __init__(self, initial: float) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _OutcomeRecordingAdapter(StubChannelAdapter):
    def __init__(
        self,
        *,
        platform_name: str = "qq",
        capabilities: AdapterCapabilities | None = None,
    ) -> None:
        super().__init__(platform_name=platform_name, capabilities=capabilities)
        self.next_outcome: SendOutcome | None = None
        self.send_gate: asyncio.Event | None = None
        self.send_entered: asyncio.Event | None = None
        self.outcome_calls: list[dict[str, Any]] = []
        self.cancelled_during_send: bool = False

    async def send_text_with_outcome(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: Any = None,
    ) -> SendOutcome:
        self.outcome_calls.append(
            {
                "target_id": target_id,
                "text": text,
                "is_private": is_private,
                "reply_message_id": reply_message_id,
            }
        )
        if self.send_entered is not None:
            self.send_entered.set()
        if self.send_gate is not None:
            try:
                await self.send_gate.wait()
            except asyncio.CancelledError:
                self.cancelled_during_send = True
                raise
        if self.next_outcome is not None:
            return self.next_outcome
        msg_id = f"out-{len(self.outcome_calls)}"
        return SendOutcome(status=SendStatus.SENT, message_id=msg_id)


def _build_brain(
    root: Path,
    *,
    extra_env: str = "",
    seal_instance: bool = True,
) -> BotBrain:
    env_file = root / ".env"
    env_file.write_text(
        "\n".join(
            (
                "BOT_NAME=极其猫",
                "COMMAND_PREFIX=暮暮",
                "ALLOWED_GROUPS=100001,bilibili:thread:90001",
                "ALLOWED_PRIVATE_USERS=10001",
                "OWNER_QQ=10001",
                "ADMIN_USERS=10001",
                "REPLY_DELAY_SECONDS=0-0",
                "FOLLOWUP_DELAY_SECONDS=0-0",
                "GROUP_COOLDOWN_SECONDS=5",
                "DIRECT_COOLDOWN_SECONDS=0",
                "MESSAGE_DEBOUNCE_SECONDS=0.01",
                "FOLLOWUP_DEBOUNCE_SECONDS=0.01",
                "LEARNING_TICK_SECONDS=7200",
                "ENABLE_AUTO_LEARNING_LOOP=true",
                "ENABLE_BILI_AUTO_BROWSE=true",
                "KB_AUTO_SEARCH=false",
                "AUTO_PROFILE_GROWTH=false",
                "STICKER_REPLY_PROBABILITY=0.0",
                "LLM_ERROR_NOTIFY_OWNER=true",
                "LLM_ERROR_NOTIFY_COOLDOWN_SECONDS=0",
                extra_env,
            )
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    instances_dir = root / "instances"
    if seal_instance:
        seal_fixture_instance(instances_dir)
    cfg = Settings(
        env_path=env_file,
        runtime_dir=root / "runtime",
        personas_dir=FIXTURE_PERSONAS_DIR,
        instances_dir=instances_dir,
        active_instance_id=FIXTURE_INSTANCE_ID,
        knowledge_db_path=root / "knowledge.db",
        logs_dir=root / "logs",
    )
    return BotBrain(cfg)


class TestDesktopSleepResilienceE2E(unittest.IsolatedAsyncioTestCase):
    async def test_scenario1_wake_probe_detects_nap_and_overnight_with_long_learning_tick(
        self,
    ) -> None:
        td = tempfile.mkdtemp(prefix="muai_e2e_s1_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = _build_brain(root)
            self.assertAlmostEqual(brain.cfg.learning_tick_seconds, 7200.0)
            # 确认旧补丁符号已彻底退役
            self.assertFalse(hasattr(LearningScheduler, "_detect_system_wake"))

            wall = _FakeClock(float(int(datetime(2026, 6, 1, 13, 0, 0).timestamp())))
            mono = _FakeClock(1000.0)
            probe = brain._learning_scheduler.create_wake_probe(
                interval_seconds=45.0,
                wall_clock=wall,
                mono_clock=mono,
            )

            # 普通 45s 周期 + 普通 180s 异步长阻塞 + 599s 亚阈值抖动 -> 0 误判
            for delta in (45.0, 180.0, 599.0):
                wall.advance(delta)
                mono.advance(delta)
                self.assertIsNone(await probe.step())
            self.assertEqual(brain.runtime_ctx.lifecycle.wake_generation, 0)
            self.assertIsNone(brain.runtime_ctx.lifecycle.last_sleep_episode)

            # 1h 午休（Windows 单调钟随睡眠同进 -> PROBE_GAP）
            wall.advance(3645.0)
            mono.advance(3645.0)
            nap_ep = await probe.step()
            self.assertIsNotNone(nap_ep)
            assert nap_ep is not None
            self.assertEqual(nap_ep.cause, SleepEpisodeCause.OS_SLEEP)
            self.assertEqual(nap_ep.detection_source, SleepDetectionSource.PROBE_GAP)
            self.assertEqual(brain.runtime_ctx.lifecycle.wake_generation, 1)
            self.assertTrue(brain.runtime_ctx.lifecycle.local_ready)
            self.assertIn("1 小时", brain.runtime_ctx.lifecycle.peek_wake_hint(now_mono=mono.now))

            # 8h 过夜休眠（单调钟暂停 -> CLOCK_DRIFT 优先归因）
            wall.advance(28845.0)
            mono.advance(45.0)
            night_ep = await probe.step()
            self.assertIsNotNone(night_ep)
            assert night_ep is not None
            self.assertEqual(night_ep.cause, SleepEpisodeCause.OS_SLEEP)
            self.assertEqual(night_ep.detection_source, SleepDetectionSource.CLOCK_DRIFT)
            self.assertEqual(brain.runtime_ctx.lifecycle.wake_generation, 2)
            self.assertIn("8 小时", brain.runtime_ctx.lifecycle.peek_wake_hint(now_mono=mono.now))
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_scenario2_cross_shutdown_restart_read_detect_catchup_then_persist(self) -> None:
        td = tempfile.mkdtemp(prefix="muai_e2e_s2_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            instances_dir = root / "instances"
            seal_fixture_instance(instances_dir)
            db_path = instances_dir / FIXTURE_INSTANCE_ID / "memory.db"

            # 预置真实 SQLite：昨夜 23:00 关机心跳 + 昨夜低精力状态
            sleep_ts = int(datetime(2026, 6, 1, 23, 0, 0).timestamp())
            wake_ts = int(datetime(2026, 6, 2, 8, 0, 0).timestamp())
            pre_store = MemoryStore(db_path)
            try:
                pre_store.scheduler_state.save_state(
                    LIFECYCLE_HEARTBEAT_STATE_KEY,
                    {
                        "last_alive_heartbeat_ts": sleep_ts,
                        "last_wake_ts": 0,
                        "last_sleep_cause": "",
                        "last_sleep_duration_sec": 0,
                    },
                    now_ts=sleep_ts,
                )
            finally:
                pre_store.close()

            # 新进程启动：构造 BotBrain 并预置昨夜低精力行
            brain = _build_brain(root, seal_instance=False)
            st = brain.state_engine.get_state()
            st.energy = 18.0
            st.satiety = 85.0
            st.satiety_updated_at = sleep_ts
            st.last_active_ts = sleep_ts
            st.updated_at = sleep_ts
            brain.state_engine.save_state(st)

            # 确认构造期尚未覆盖旧心跳
            before_boot = read_persisted_heartbeat(brain.memory.scheduler_state)
            assert before_boot is not None
            self.assertEqual(before_boot["last_alive_heartbeat_ts"], sleep_ts)

            # 启动追赶：先读旧心跳 -> 判定 SHUTDOWN -> 分段精力满值 -> 生成苏醒体感 -> 最后写回心跳
            ep = await brain._learning_scheduler.bootstrap_lifecycle_on_startup(
                now_ts=wake_ts,
                now_mono=500.0,
            )
            self.assertIsNotNone(ep)
            assert ep is not None
            self.assertEqual(ep.cause, SleepEpisodeCause.SHUTDOWN)
            self.assertEqual(ep.detection_source, SleepDetectionSource.STARTUP_HEARTBEAT)
            self.assertEqual(ep.duration_sec, 9 * 3600)
            self.assertAlmostEqual(brain.state_engine.get_state().energy, 100.0)
            self.assertTrue(brain.runtime_ctx.lifecycle.local_ready)
            self.assertEqual(
                brain.runtime_ctx.lifecycle.peek_wake_hint(now_mono=505.0),
                "刚睡了约 9 小时醒来",
            )
            after_boot = read_persisted_heartbeat(brain.memory.scheduler_state)
            assert after_boot is not None
            self.assertEqual(after_boot["last_alive_heartbeat_ts"], wake_ts)
            self.assertEqual(after_boot["last_sleep_cause"], "shutdown")
            self.assertEqual(after_boot["last_sleep_duration_sec"], 9 * 3600)
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_scenario3_two_state_readiness_gate_scope_isolation_and_no_deadlock(self) -> None:
        td = tempfile.mkdtemp(prefix="muai_e2e_s3_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = _build_brain(root)
            adapter = _OutcomeRecordingAdapter(platform_name="qq")
            brain.register_adapter(adapter)

            ran: list[str] = []

            async def _fake_learning(now_ts: int | None = None) -> dict[str, Any]:
                del now_ts
                ran.append("learning")
                return {}

            async def _fake_browse(now_ts: int | None = None) -> Any:
                del now_ts
                ran.append("bili_browse")
                return None

            async def _fake_proactive(now_ts: int | None = None) -> list[Any]:
                del now_ts
                ran.append("proactive")
                return []

            setattr(brain, "run_learning_tick", _fake_learning)  # noqa: B010
            setattr(brain, "run_bili_auto_browse_tick", _fake_browse)  # noqa: B010
            setattr(brain, "run_proactive_tick", _fake_proactive)  # noqa: B010

            ep = SleepEpisode(
                start_ts=1_750_000_000,
                end_ts=1_750_007_200,
                cause=SleepEpisodeCause.OS_SLEEP,
                offline_gap_detected=True,
                detection_source=SleepDetectionSource.CLOCK_DRIFT,
            )
            await brain._learning_scheduler.handle_sleep_episode(
                ep, now_ts=ep.end_ts, now_mono=10.0
            )

            # QQ 断线状态下，30s 稳定窗过后非 QQ 后台任务放行，QQ 主动分享继续被门控拦截
            brain.on_platform_connection_change("qq", False)
            deferred = await brain._learning_scheduler.run_scheduled_cycle(
                now_ts=ep.end_ts + 35,
                now_mono=45.0,
            )
            self.assertTrue(deferred)
            self.assertEqual(ran, ["learning", "bili_browse"])

            # QQ 握手上线并稳定满 20s 防抖后主动分享自动放行
            ran.clear()
            brain.runtime_ctx.lifecycle.on_platform_connection_change("qq", True, now_mono=50.0)
            self.assertTrue(
                await brain._learning_scheduler.run_scheduled_cycle(
                    now_ts=ep.end_ts + 60,
                    now_mono=60.0,
                )
            )
            self.assertEqual(ran, ["learning", "bili_browse"])

            ran.clear()
            self.assertFalse(
                await brain._learning_scheduler.run_scheduled_cycle(
                    now_ts=ep.end_ts + 75,
                    now_mono=75.0,
                )
            )
            self.assertEqual(ran, ["learning", "bili_browse", "proactive"])

            # 无任何实时适配器挂载时不死锁
            ran.clear()
            brain.runtime_ctx.adapters.clear()
            brain.runtime_ctx.runtime.proactive_schedule.reset()
            self.assertFalse(
                await brain._learning_scheduler.run_scheduled_cycle(
                    now_ts=ep.end_ts + 80,
                    now_mono=80.0,
                )
            )
            self.assertEqual(ran, ["learning", "bili_browse"])
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_scenario4_pre_dispatch_cancel_releases_budget_and_never_cancels_outbound(
        self,
    ) -> None:
        td = tempfile.mkdtemp(prefix="muai_e2e_s4_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = _build_brain(root)
            adapter = _OutcomeRecordingAdapter(platform_name="qq")
            brain.register_adapter(adapter)

            # 4A: 在途 LLM 生成跨唤醒 -> 立即取消、TokenBudget 预占归零、零回复、零主人告警
            llm_started = asyncio.Event()
            llm_cancelled = False

            class _SlowHangingProvider:
                def __init__(self) -> None:
                    self._caps = ProviderCapabilities(
                        supports_chat=True,
                        supports_vision=True,
                        supports_structured_schema=True,
                        supports_tools=True,
                        supports_embeddings=True,
                        supports_thinking=True,
                        supports_prefix_cache=True,
                    )

                @property
                def name(self) -> str:
                    return "stub"

                @property
                def capabilities(self) -> ProviderCapabilities:
                    return self._caps

                async def generate(self, request: LLMRequest) -> LLMResponse:
                    nonlocal llm_cancelled
                    del request
                    llm_started.set()
                    try:
                        await asyncio.sleep(10.0)
                    except asyncio.CancelledError:
                        llm_cancelled = True
                        raise
                    return LLMResponse(text="stale")

                async def embed(self, texts: Any, **kwargs: Any) -> Any:
                    del texts, kwargs
                    raise NotImplementedError

                async def aclose(self) -> None:
                    return None

            brain.llm.router = ProviderRouter(primary=_SlowHangingProvider())
            now_ts = int(time.time())
            dm_msg = IncomingMessage(
                platform="qq",
                session_id="qq:dm:10001",
                target_id="10001",
                user_id="qq:user:10001",
                self_id="qq:user:999999",
                message_id="s4-cancel-1",
                nickname="主人",
                text="帮我想想",
                display_content="帮我想想",
                is_private=True,
                created_at=now_ts,
            )
            row_id = brain.memory.save_message(
                session_id=dm_msg.session_id,
                message_id=dm_msg.message_id,
                user_id=dm_msg.user_id,
                nickname=dm_msg.nickname,
                role="user",
                content=dm_msg.display_content,
                created_at=now_ts,
            )
            pending = brain._reply_pipeline.make_pending_item(
                adapter, dm_msg, dm_msg.display_content, row_id, is_direct=True
            )
            in_flight_task = asyncio.create_task(
                brain._reply_pipeline.flush_burst(dm_msg.session_id, [pending])
            )
            await asyncio.wait_for(llm_started.wait(), timeout=2.0)

            # 确认此时 TokenBudget 有活跃预占
            assert brain.llm.last_budget_decision is not None
            date_key = brain.llm.last_budget_decision.local_date
            during_usage = brain.memory.token_budget.get_daily_usage(date_key)
            assert during_usage is not None
            self.assertGreater(during_usage.reserved_tokens, 0)

            # 模拟系统休眠唤醒：取消未外发任务，释放预占，零告警零兜底
            ep = SleepEpisode(
                start_ts=now_ts,
                end_ts=now_ts + 3600,
                cause=SleepEpisodeCause.OS_SLEEP,
                offline_gap_detected=True,
                detection_source=SleepDetectionSource.CLOCK_DRIFT,
            )
            await brain._learning_scheduler.handle_sleep_episode(ep, now_ts=ep.end_ts)
            await asyncio.wait_for(in_flight_task, timeout=2.0)

            self.assertTrue(llm_cancelled)
            after_usage = brain.memory.token_budget.get_daily_usage(date_key)
            assert after_usage is not None
            self.assertEqual(after_usage.reserved_tokens, 0)
            self.assertEqual(after_usage.used_tokens, 0)
            self.assertEqual(adapter.outcome_calls, [])
            self.assertEqual(brain.llm.error_reporter.total_errors, 0)

            # 4B: 已进入外发阶段（send_text_with_outcome）的请求严禁被唤醒强取消
            class _QuickOkProvider(_SlowHangingProvider):
                async def generate(self, request: LLMRequest) -> LLMResponse:
                    del request
                    await asyncio.sleep(0.02)
                    return LLMResponse(
                        text="正在外发的正常回复",
                        usage={"prompt_token_count": 10, "candidates_token_count": 6},
                        provider="stub",
                        model="stub-m",
                    )

            brain.llm.router = ProviderRouter(primary=_QuickOkProvider())
            adapter.send_entered = asyncio.Event()
            adapter.send_gate = asyncio.Event()

            dm_msg2 = IncomingMessage(
                platform="qq",
                session_id="qq:dm:10001",
                target_id="10001",
                user_id="qq:user:10001",
                self_id="qq:user:999999",
                message_id="s4-outbound-1",
                nickname="主人",
                text="发出去别取消",
                display_content="发出去别取消",
                is_private=True,
                created_at=now_ts + 10,
            )
            row_id2 = brain.memory.save_message(
                session_id=dm_msg2.session_id,
                message_id=dm_msg2.message_id,
                user_id=dm_msg2.user_id,
                nickname=dm_msg2.nickname,
                role="user",
                content=dm_msg2.display_content,
                created_at=now_ts + 10,
            )
            pending2 = brain._reply_pipeline.make_pending_item(
                adapter, dm_msg2, dm_msg2.display_content, row_id2, is_direct=True
            )
            outbound_task = asyncio.create_task(
                brain._reply_pipeline.flush_burst(dm_msg2.session_id, [pending2])
            )
            await asyncio.wait_for(adapter.send_entered.wait(), timeout=2.0)

            # 在外发进行中触发新的唤醒：严禁取消正在外发的 send_text_with_outcome
            ep2 = SleepEpisode(
                start_ts=now_ts + 10,
                end_ts=now_ts + 3610,
                cause=SleepEpisodeCause.OS_SLEEP,
                offline_gap_detected=True,
                detection_source=SleepDetectionSource.PROBE_GAP,
            )
            await brain._learning_scheduler.handle_sleep_episode(ep2, now_ts=ep2.end_ts)
            adapter.send_gate.set()
            await asyncio.wait_for(outbound_task, timeout=2.0)

            self.assertFalse(adapter.cancelled_during_send)
            self.assertEqual(len(adapter.outcome_calls), 1)
            self.assertEqual(adapter.outcome_calls[0]["text"], "正在外发的正常回复")
            assistant_msgs = [
                m
                for m in brain.memory.get_recent_messages(dm_msg2.session_id, limit=10)
                if m.role == "assistant"
            ]
            self.assertEqual(len(assistant_msgs), 1)
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_scenario5_and_6_failure_exit_three_state_prefix_sha256_and_public_zero_wake_hint(
        self,
    ) -> None:
        td = tempfile.mkdtemp(prefix="muai_e2e_s56_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = _build_brain(root)
            qq_adapter = _OutcomeRecordingAdapter(platform_name="qq")
            bili_adapter = _OutcomeRecordingAdapter(
                platform_name="bilibili",
                capabilities=AdapterCapabilities(is_public_channel=True),
            )
            brain.register_adapter(qq_adapter)
            brain.register_adapter(bili_adapter)

            prefix_sha_before = hashlib.sha256(
                brain.fixed_system_prefix.encode("utf-8")
            ).hexdigest()

            # 先在唤醒前采集私聊与公域的 system_instruction SHA-256 基线，验证唤醒前后字节级完全一致
            captured_requests: list[LLMRequest] = []

            class _CapturingOkProvider:
                def __init__(self) -> None:
                    self._caps = ProviderCapabilities(
                        supports_chat=True,
                        supports_vision=True,
                        supports_structured_schema=True,
                        supports_tools=True,
                        supports_thinking=True,
                        supports_prefix_cache=True,
                    )

                @property
                def name(self) -> str:
                    return "gemini"

                @property
                def capabilities(self) -> ProviderCapabilities:
                    return self._caps

                async def generate(self, request: LLMRequest) -> LLMResponse:
                    captured_requests.append(request)
                    return LLMResponse(
                        text="刚醒来精神不错~",
                        usage={"prompt_token_count": 12, "candidates_token_count": 6},
                        provider="gemini",
                        model="gemini-m",
                    )

                async def embed(self, texts: Any, **kwargs: Any) -> Any:
                    del texts, kwargs
                    raise NotImplementedError

                async def aclose(self) -> None:
                    return None

            brain.llm.router = ProviderRouter(primary=_CapturingOkProvider())
            now_ts = int(time.time())
            dm_baseline_msg = IncomingMessage(
                platform="qq",
                session_id="qq:dm:10001",
                target_id="10001",
                user_id="qq:user:10001",
                self_id="qq:user:999999",
                message_id="s6-base-dm",
                nickname="主人",
                text="晚安",
                display_content="晚安",
                is_private=True,
                created_at=now_ts - 10,
            )
            r_base_dm = brain.memory.save_message(
                session_id=dm_baseline_msg.session_id,
                message_id=dm_baseline_msg.message_id,
                user_id=dm_baseline_msg.user_id,
                nickname=dm_baseline_msg.nickname,
                role="user",
                content=dm_baseline_msg.display_content,
                created_at=now_ts - 10,
            )
            p_base_dm = brain._reply_pipeline.make_pending_item(
                qq_adapter,
                dm_baseline_msg,
                dm_baseline_msg.display_content,
                r_base_dm,
                is_direct=True,
            )
            qq_adapter.next_outcome = SendOutcome(status=SendStatus.FAILED, reason="baseline_only")
            await brain._reply_pipeline.flush_burst(dm_baseline_msg.session_id, [p_base_dm])
            dm_sys_sha_before = hashlib.sha256(
                captured_requests[-1].system_instruction.encode("utf-8")
            ).hexdigest()

            pub_baseline_msg = IncomingMessage(
                platform="bilibili",
                session_id="bilibili:thread:90001",
                target_id="90001",
                user_id="bilibili:user:80001",
                self_id="bilibili:user:999999",
                message_id="s6-base-pub",
                nickname="观众",
                text="前排打卡",
                display_content="前排打卡",
                is_private=False,
                created_at=now_ts - 9,
            )
            r_base_pub = brain.memory.save_message(
                session_id=pub_baseline_msg.session_id,
                message_id=pub_baseline_msg.message_id,
                user_id=pub_baseline_msg.user_id,
                nickname=pub_baseline_msg.nickname,
                role="user",
                content=pub_baseline_msg.display_content,
                created_at=now_ts - 9,
            )
            p_base_pub = brain._reply_pipeline.make_pending_item(
                bili_adapter,
                pub_baseline_msg,
                pub_baseline_msg.display_content,
                r_base_pub,
                is_direct=True,
            )
            bili_adapter.next_outcome = SendOutcome(
                status=SendStatus.FAILED, reason="baseline_only"
            )
            await brain._reply_pipeline.flush_burst(pub_baseline_msg.session_id, [p_base_pub])
            pub_sys_sha_before = hashlib.sha256(
                captured_requests[-1].system_instruction.encode("utf-8")
            ).hexdigest()
            qq_adapter.outcome_calls.clear()
            bili_adapter.outcome_calls.clear()
            qq_adapter.next_outcome = None
            bili_adapter.next_outcome = None

            # 触发 7 小时苏醒，产出一次性苏醒体感
            ep = SleepEpisode(
                start_ts=1_750_000_000,
                end_ts=1_750_025_200,
                cause=SleepEpisodeCause.SHUTDOWN,
                offline_gap_detected=True,
                detection_source=SleepDetectionSource.STARTUP_HEARTBEAT,
            )
            await brain._learning_scheduler.handle_sleep_episode(ep, now_ts=ep.end_ts)

            # 5A: 真实 GeminiLLM 失败 -> 结构化失败出口纯瞬态发送，物理绕过 assistant 记忆与计数
            class _FailingProvider:
                def __init__(self) -> None:
                    self._caps = ProviderCapabilities(
                        supports_chat=True,
                        supports_tools=True,
                        supports_thinking=True,
                        supports_prefix_cache=True,
                    )

                @property
                def name(self) -> str:
                    return "gemini"

                @property
                def capabilities(self) -> ProviderCapabilities:
                    return self._caps

                async def generate(self, request: LLMRequest) -> LLMResponse:
                    del request
                    raise ProviderError(
                        "unknown_error",
                        "Gemini 调用发生未分类异常",
                        provider="gemini",
                        capability="chat",
                        model="gemini-m",
                    )

                async def embed(self, texts: Any, **kwargs: Any) -> Any:
                    del texts, kwargs
                    raise NotImplementedError

                async def aclose(self) -> None:
                    return None

            brain.llm.router = ProviderRouter(primary=_FailingProvider())
            dm_fail_msg = IncomingMessage(
                platform="qq",
                session_id="qq:dm:10001",
                target_id="10001",
                user_id="qq:user:10001",
                self_id="qq:user:999999",
                message_id="s5-fail-1",
                nickname="主人",
                text="刚醒吗",
                display_content="刚醒吗",
                is_private=True,
                created_at=now_ts,
            )
            r_fail = brain.memory.save_message(
                session_id=dm_fail_msg.session_id,
                message_id=dm_fail_msg.message_id,
                user_id=dm_fail_msg.user_id,
                nickname=dm_fail_msg.nickname,
                role="user",
                content=dm_fail_msg.display_content,
                created_at=now_ts,
            )
            p_fail = brain._reply_pipeline.make_pending_item(
                qq_adapter, dm_fail_msg, dm_fail_msg.display_content, r_fail, is_direct=True
            )
            await brain._reply_pipeline.flush_burst(dm_fail_msg.session_id, [p_fail])
            self.assertEqual(len(qq_adapter.outcome_calls), 1)
            self.assertEqual(brain.runtime_ctx.reply_count, 0)
            self.assertEqual(
                [
                    m
                    for m in brain.memory.get_recent_messages("qq:dm:10001", limit=10)
                    if m.role == "assistant"
                ],
                [],
            )
            self.assertNotEqual(brain.runtime_ctx.lifecycle.peek_wake_hint(), "")

            # 6: 验证公域零苏醒体感注入、私聊动态尾部注入与固定前缀 SHA-256 零变化
            brain.llm.router = ProviderRouter(primary=_CapturingOkProvider())

            # 6A: 公域评论区：零 wake_hint 注入，不核销私聊 wake_hint，固定前缀 SHA-256 不变
            pub_msg = IncomingMessage(
                platform="bilibili",
                session_id="bilibili:thread:90001",
                target_id="90001",
                user_id="bilibili:user:80001",
                self_id="bilibili:user:999999",
                message_id="s6-pub-1",
                nickname="观众",
                text="这个视频不错",
                display_content="这个视频不错",
                is_private=False,
                created_at=now_ts + 2,
            )
            r_pub = brain.memory.save_message(
                session_id=pub_msg.session_id,
                message_id=pub_msg.message_id,
                user_id=pub_msg.user_id,
                nickname=pub_msg.nickname,
                role="user",
                content=pub_msg.display_content,
                created_at=now_ts + 2,
            )
            p_pub = brain._reply_pipeline.make_pending_item(
                bili_adapter, pub_msg, pub_msg.display_content, r_pub, is_direct=True
            )
            await brain._reply_pipeline.flush_burst(pub_msg.session_id, [p_pub])
            pub_req = captured_requests[-1]
            self.assertEqual(
                hashlib.sha256(brain.fixed_system_prefix.encode("utf-8")).hexdigest(),
                prefix_sha_before,
            )
            self.assertEqual(
                hashlib.sha256(pub_req.system_instruction.encode("utf-8")).hexdigest(),
                pub_sys_sha_before,
            )
            pub_user_text = "\n".join(
                part.text for msg in pub_req.messages for part in msg.parts if part.text
            )
            self.assertNotIn("刚睡了约 7 小时醒来", pub_user_text)
            self.assertNotIn("[苏醒体感]", pub_user_text)
            self.assertNotEqual(brain.runtime_ctx.lifecycle.peek_wake_hint(), "")

            # 6B: 私聊发包 UNCONFIRMED -> 不写记忆、不重发、保留 wake_hint
            qq_adapter.outcome_calls.clear()
            qq_adapter.next_outcome = SendOutcome(status=SendStatus.UNCONFIRMED, reason="timeout")
            dm_ok_msg = IncomingMessage(
                platform="qq",
                session_id="qq:dm:10001",
                target_id="10001",
                user_id="qq:user:10001",
                self_id="qq:user:999999",
                message_id="s6-dm-1",
                nickname="主人",
                text="睡醒了吗",
                display_content="睡醒了吗",
                is_private=True,
                created_at=now_ts + 3,
            )
            r_dm1 = brain.memory.save_message(
                session_id=dm_ok_msg.session_id,
                message_id=dm_ok_msg.message_id,
                user_id=dm_ok_msg.user_id,
                nickname=dm_ok_msg.nickname,
                role="user",
                content=dm_ok_msg.display_content,
                created_at=now_ts + 3,
            )
            p_dm1 = brain._reply_pipeline.make_pending_item(
                qq_adapter, dm_ok_msg, dm_ok_msg.display_content, r_dm1, is_direct=True
            )
            await brain._reply_pipeline.flush_burst(dm_ok_msg.session_id, [p_dm1])
            self.assertEqual(len(qq_adapter.outcome_calls), 1)
            dm_req1 = captured_requests[-1]
            self.assertEqual(
                hashlib.sha256(dm_req1.system_instruction.encode("utf-8")).hexdigest(),
                dm_sys_sha_before,
            )
            dm_user_text1 = "\n".join(
                part.text for msg in dm_req1.messages for part in msg.parts if part.text
            )
            self.assertIn("刚睡了约 7 小时醒来", dm_user_text1)
            self.assertNotIn("刚睡了约 7 小时醒来", dm_req1.system_instruction)
            self.assertEqual(
                [
                    m
                    for m in brain.memory.get_recent_messages("qq:dm:10001", limit=10)
                    if m.role == "assistant"
                ],
                [],
            )
            self.assertNotEqual(brain.runtime_ctx.lifecycle.peek_wake_hint(), "")

            # 6C: 私聊 SENT（status=ok 无 message_id）-> 写入记忆并核销一次性苏醒体感
            qq_adapter.next_outcome = SendOutcome(status=SendStatus.SENT, message_id=None)
            await brain._reply_pipeline.flush_burst(dm_ok_msg.session_id, [p_dm1])
            assistant_after = [
                m
                for m in brain.memory.get_recent_messages("qq:dm:10001", limit=10)
                if m.role == "assistant"
            ]
            self.assertEqual(len(assistant_after), 1)
            self.assertEqual(brain.runtime_ctx.lifecycle.peek_wake_hint(), "")

            # 6D: 验证 start_background_services() 与 shutdown() 启停 WakeProbe 无泄漏
            await brain.start_background_services()
            self.assertIsNotNone(brain._wake_probe_task)
            assert brain._wake_probe_task is not None
            self.assertFalse(brain._wake_probe_task.done())
            await brain.shutdown()
            self.assertIsNone(brain._wake_probe_task)
            brain = None
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    def test_main_wiring_injects_connection_callback_into_qq_adapter_factory(self) -> None:
        main_src = (Path(__file__).resolve().parents[2] / "src" / "main.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("on_connection_change=brain.on_platform_connection_change", main_src)
        # 确认 BotBrain 暴露平台无关连接状态回调并更新 RuntimeContext.lifecycle
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = _build_brain(root)
            try:
                brain.on_platform_connection_change("qq", True)
                self.assertIn("qq", brain.runtime_ctx.lifecycle.adapter_ready_since)
                brain.on_platform_connection_change("qq", False)
                self.assertNotIn("qq", brain.runtime_ctx.lifecycle.adapter_ready_since)
            finally:
                asyncio.run(brain.shutdown())
                clear_readonly_tree(root)


if __name__ == "__main__":
    unittest.main()
