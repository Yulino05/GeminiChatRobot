"""v0.6.2 Phase 5 离线串联测试：公域风控内核（shadow 比对 / active 接管）、出站幂等崩溃恢复与跨重启持久熔断。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs

import httpx

import tests  # noqa: F401
from adapters.bilibili import BiliApprovalStore, BilibiliAdapter, BiliSendResult, BiliThreadStore
from adapters.common import ProcessedEventStore, RateLimitConfig, SlidingWindowRateLimiter
from core.config import PROVOCATION_RULES_PATH, Settings
from core.memory import (
    LATEST_SCHEMA_VERSION,
    MemoryStore,
    OutboundIntentStatus,
    ScopeRuntimeState,
    make_risk_global_session_id,
)
from core.simulation import ProvocationFilter
from integrations.bilibili import BiliAuthManager, BilibiliClient, BiliCredentials


class _AutoReplyPublicBrain:
    """串联测试用轻量核心桩：接收规范化公域入站消息后直接经适配器统一发评入口回帖。"""

    def __init__(self, memory: MemoryStore) -> None:
        self.memory = memory
        self.incoming: list[Any] = []
        self.reply_text: str = "这段工程电容细节讲得很清楚喵~"

    def register_adapter(self, adapter: Any) -> None:
        return None

    async def handle_incoming(self, incoming: Any, adapter: Any) -> None:
        self.incoming.append(incoming)
        await adapter.send_text(
            target_id=incoming.target_id,
            text=self.reply_text,
            is_private=False,
            reply_message_id=incoming.reply_message_id,
        )


class TestBiliPublicRiskKernelPhase5(unittest.IsolatedAsyncioTestCase):
    async def test_e2e_public_risk_kernel_active_closed_loop_across_restarts(self) -> None:
        """计划 §五.2 必选跨模块真实串联闭环：
        MemoryStore(v6) + RuntimeStateRepository + BiliThreadStore + BiliApprovalStore
        + reduce_risk_state + ProvocationFilter + BilibiliAdapter（仅 Mock httpx.MockTransport）。
        """
        current_ts = 1_765_000_000
        current_date = "2026-12-28"
        at_feed_items: list[dict[str, Any]] = []
        reply_feed_items: list[dict[str, Any]] = []
        posted_requests: list[dict[str, str]] = []
        next_http_status = 200
        next_rpid = 8000
        owner_alerts: list[str] = []

        def _mock_bili_transport(request: httpx.Request) -> httpx.Response:
            nonlocal next_rpid
            url_str = str(request.url)
            if "/x/msgfeed/at" in url_str:
                return httpx.Response(
                    200,
                    json={"code": 0, "data": {"items": list(at_feed_items)}},
                )
            if "/x/msgfeed/reply" in url_str:
                return httpx.Response(
                    200,
                    json={"code": 0, "data": {"items": list(reply_feed_items)}},
                )
            if "/x/v2/reply/add" in url_str:
                parsed = {
                    k: v[0] if v else ""
                    for k, v in parse_qs(request.content.decode("utf-8")).items()
                }
                posted_requests.append(parsed)
                if next_http_status != 200:
                    return httpx.Response(next_http_status, text="Risk Blocked")
                next_rpid += 1
                return httpx.Response(
                    200,
                    json={"code": 0, "message": "0", "data": {"rpid": next_rpid}},
                )
            return httpx.Response(200, json={"code": 0, "data": {}})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "ENABLE_BILIBILI_ADAPTER=true",
                        "BILI_COMMENT_MODE=reply_and_at",
                        "BILI_DRY_RUN=false",
                        "RISK_KERNEL_MODE=active",
                        "BILI_THREAD_MAX_REPLIES=2",
                        "BILI_ALLOWED_VIDEO_OIDS=BV1xx411c7mD,654321",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cfg = Settings(
                env_path=env_path,
                runtime_dir=root / "runtime",
                provocation_rules_path=PROVOCATION_RULES_PATH,
            )
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s_tok", bili_jct="c_tok", dede_user_id="888999")
            )

            memory = MemoryStore(root / "memory.db")
            try:
                self.assertEqual(memory.db.schema_version, LATEST_SCHEMA_VERSION)
                self.assertGreaterEqual(LATEST_SCHEMA_VERSION, 6)
                brain = _AutoReplyPublicBrain(memory)

                def _make_adapter(http_client: httpx.AsyncClient) -> BilibiliAdapter:
                    return BilibiliAdapter(
                        cfg,
                        brain,
                        client=BilibiliClient(auth=auth, http_client=http_client),
                        auth=auth,
                        thread_store=BiliThreadStore(cfg.runtime_dir / "bili_thread_store.json"),
                        approval_store=BiliApprovalStore(
                            cfg.runtime_dir / "bili_approval_queue.json",
                            clock=lambda: float(current_ts),
                        ),
                        dedup_store=ProcessedEventStore(
                            cfg.runtime_dir / "bili_processed_events.json"
                        ),
                        provocation_filter=ProvocationFilter(PROVOCATION_RULES_PATH),
                        on_risk_alert=lambda msg: owner_alerts.append(msg),
                        send_delay_range=(0.0, 0.0),
                        wall_clock=lambda: float(current_ts),
                        local_date_fn=lambda _ts: current_date,
                    )

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(_mock_bili_transport)
                ) as http_client:
                    adapter1 = _make_adapter(http_client)
                    self.assertEqual(adapter1.risk_kernel_mode, "active")

                    # 1) 首次友善 @ 入站 -> bilibili:thread:<token> -> provocation 放行 -> 入审批队列（0 发评、0 意图）
                    at_feed_items.append(
                        {
                            "id": 101,
                            "at_time": current_ts,
                            "user": {"mid": 50001, "nickname": "友善舰长"},
                            "item": {
                                "type": "reply",
                                "business_id": 1,
                                "subject_id": 654321,
                                "root_id": 0,
                                "source_id": 5001,
                                "target_id": 0,
                                "source_content": "@暮暮 这个电容分配方案怎么看？",
                                "root_reply_content": "",
                                "title": "工程实测",
                                "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                            },
                        }
                    )
                    self.assertEqual(await adapter1.poll_once(), 1)
                    self.assertEqual(len(brain.incoming), 1)
                    thread_sid = brain.incoming[0].session_id
                    thread_token = brain.incoming[0].target_id
                    self.assertTrue(thread_sid.startswith("bilibili:thread:bili-msg-"))
                    self.assertNotIn("654321", thread_sid)
                    self.assertEqual(posted_requests, [])
                    self.assertEqual(memory.runtime_state.list_outbound_intents(), [])

                    pending1 = adapter1.list_pending_approvals(now_ts=current_ts)
                    self.assertEqual(len(pending1), 1)
                    aid_1 = pending1[0].approval_id
                    self.assertEqual(pending1[0].public_token, thread_token)

                    # 2) 重启恢复构造新 BilibiliAdapter -> /b站通过 预占 outbound_intents 实弹发评并单事务写回双行运行态
                    current_ts += 10
                    adapter2 = _make_adapter(http_client)
                    res_1 = await adapter2.approve_pending_comment(aid_1, now_ts=current_ts)
                    self.assertTrue(res_1.ok)
                    self.assertEqual(res_1.status, "sent")
                    self.assertEqual(res_1.external_id, "8001")
                    self.assertEqual(len(posted_requests), 1)

                    intent_1 = memory.runtime_state.get_outbound_intent(f"bili_approval:{aid_1}")
                    self.assertIsNotNone(intent_1)
                    assert intent_1 is not None
                    self.assertIs(intent_1.status, OutboundIntentStatus.SENT)
                    self.assertEqual(intent_1.session_id, thread_sid)
                    self.assertEqual(intent_1.external_ref, "8001")

                    g_state, t_state = memory.runtime_state.get_risk_states(
                        make_risk_global_session_id("bilibili"),
                        thread_sid,
                    )
                    assert t_state is not None
                    self.assertEqual(g_state.daily_quota_used, 1)
                    self.assertEqual(g_state.daily_quota_date, "2026-12-28")
                    self.assertEqual(g_state.cooldown_until_ts, current_ts + 45)
                    self.assertEqual(t_state.thread_turns_used, 1)

                    # 3) 过 60s（>45s 冷却）同楼第 2 轮路人回复 -> 复用同一 session_id -> 发评成功达 max_thread_turns=2
                    current_ts += 60
                    at_feed_items.clear()
                    reply_feed_items.append(
                        {
                            "id": 102,
                            "reply_time": current_ts,
                            "user": {"mid": 50002, "nickname": "路人乙"},
                            "item": {
                                "type": "reply",
                                "business_id": 1,
                                "subject_id": 654321,
                                "root_id": 5001,
                                "source_id": 5002,
                                "target_id": 8001,
                                "source_content": "护盾电容优先级呢？",
                                "root_reply_content": "@暮暮 这个电容分配方案怎么看？",
                                "target_reply_content": brain.reply_text,
                                "title": "工程实测",
                                "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                            },
                        }
                    )
                    self.assertEqual(await adapter2.poll_once(), 1)
                    self.assertEqual(len(brain.incoming), 2)
                    self.assertEqual(brain.incoming[1].session_id, thread_sid)
                    pending2 = adapter2.list_pending_approvals(now_ts=current_ts)
                    self.assertEqual(len(pending2), 1)
                    aid_2 = pending2[0].approval_id

                    res_2 = await adapter2.approve_pending_comment(aid_2, now_ts=current_ts)
                    self.assertTrue(res_2.ok)
                    self.assertEqual(len(posted_requests), 2)
                    _, t_state_after_2 = memory.runtime_state.get_risk_states(
                        make_risk_global_session_id("bilibili"),
                        thread_sid,
                    )
                    assert t_state_after_2 is not None
                    self.assertEqual(t_state_after_2.thread_turns_used, 2)

                    # 4) 再过 60s（甚至模拟进程再次重启），同楼第 3 轮回复触达 max_thread_turns=2 跨重启止损拦截
                    current_ts += 60
                    adapter3 = _make_adapter(http_client)
                    reply_feed_items[:] = [
                        {
                            "id": 103,
                            "reply_time": current_ts,
                            "user": {"mid": 50003, "nickname": "路人丙"},
                            "item": {
                                "type": "reply",
                                "business_id": 1,
                                "subject_id": 654321,
                                "root_id": 5001,
                                "source_id": 5003,
                                "target_id": 8002,
                                "source_content": "那武器电容还要留多少？",
                                "root_reply_content": "@暮暮 这个电容分配方案怎么看？",
                                "target_reply_content": brain.reply_text,
                                "title": "工程实测",
                                "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                            },
                        }
                    ]
                    self.assertEqual(await adapter3.poll_once(), 1)
                    self.assertEqual(brain.incoming[2].session_id, thread_sid)
                    # 因单楼已满 2 轮，_send_text_unlocked 在入审批队列前即被核心 Reducer 止损拦截
                    self.assertEqual(adapter3.list_pending_approvals(now_ts=current_ts), [])
                    self.assertEqual(len(posted_requests), 2)

                    # 5) 另一条全新评论楼首次 @ 不受单楼止损影响，正常入队；但审批发评遭遇 HTTP 412 -> 触发 6h 持久熔断
                    reply_feed_items.clear()
                    at_feed_items[:] = [
                        {
                            "id": 104,
                            "at_time": current_ts,
                            "user": {"mid": 50004, "nickname": "新楼观众"},
                            "item": {
                                "type": "reply",
                                "business_id": 1,
                                "subject_id": 654321,
                                "root_id": 0,
                                "source_id": 6001,
                                "target_id": 0,
                                "source_content": "@暮暮 新楼请教一下跃迁油耗",
                                "root_reply_content": "",
                                "title": "工程实测",
                                "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                            },
                        }
                    ]
                    self.assertEqual(await adapter3.poll_once(), 1)
                    pending_new = adapter3.list_pending_approvals(now_ts=current_ts)
                    self.assertEqual(len(pending_new), 1)
                    aid_412 = pending_new[0].approval_id

                    next_http_status = 412
                    trip_ts = current_ts + 5
                    current_ts = trip_ts
                    res_412 = await adapter3.approve_pending_comment(aid_412, now_ts=current_ts)
                    self.assertFalse(res_412.ok)
                    self.assertEqual(res_412.status, "http_412")
                    self.assertEqual(len(posted_requests), 3)
                    self.assertTrue(adapter3.circuit_breaker.is_open(float(current_ts)))

                    intent_412 = memory.runtime_state.get_outbound_intent(
                        f"bili_approval:{aid_412}"
                    )
                    assert intent_412 is not None
                    self.assertIs(intent_412.status, OutboundIntentStatus.FAILED)
                    self.assertEqual(intent_412.error_category, "http_412")

                    # 6) 推进 1200s（仍在 6h 熔断期内）并彻底重建 BilibiliAdapter 模拟进程重启：
                    #    新实例启动即同步镜像 circuit_breaker.is_open()==True（剩余 20400s），且拦截一切发评与审批
                    current_ts = trip_ts + 1200
                    next_http_status = 200
                    adapter4 = _make_adapter(http_client)
                    self.assertTrue(adapter4.circuit_breaker.is_open(float(current_ts)))
                    self.assertAlmostEqual(
                        adapter4.circuit_breaker.remaining_seconds(float(current_ts)),
                        20400.0,
                    )

                    # 熔断期内发评直接返回 breaker_open；预存待审单保留 pending 不发请求、不写 outbound_intents
                    blocked_send = await adapter4.send_thread_reply(
                        public_token="bili-msg-any",
                        text="熔断期内草稿",
                    )
                    self.assertEqual(blocked_send, BiliSendResult(False, "breaker_open"))

                    queued_for_retry = adapter4.approval_store.enqueue(
                        kind="reply",
                        oid=654321,
                        root=7001,
                        parent=7001,
                        sender_mid="50005",
                        text="熔断解除后再发的草稿",
                        cache_key="video:bili:BV1xx411c7mD",
                        public_token="bili-thread-retry-after-breaker",
                        now_ts=current_ts,
                    )
                    assert queued_for_retry is not None
                    retry_blocked = await adapter4.approve_pending_comment(
                        queued_for_retry.approval_id,
                        now_ts=current_ts,
                    )
                    self.assertFalse(retry_blocked.ok)
                    self.assertEqual(retry_blocked.status, "breaker_open")
                    self.assertEqual(retry_blocked.item_status, "pending")
                    self.assertIsNone(
                        memory.runtime_state.get_outbound_intent(
                            f"bili_approval:{queued_for_retry.approval_id}"
                        )
                    )
                    self.assertEqual(len(posted_requests), 3)

                    # 6 小时熔断期满后（trip_ts + 21601），该 pending 审批单可重试成功发送
                    current_ts = trip_ts + 21601
                    retry_ok = await adapter4.approve_pending_comment(
                        queued_for_retry.approval_id,
                        now_ts=current_ts,
                    )
                    self.assertTrue(retry_ok.ok)
                    self.assertEqual(retry_ok.status, "sent")
                    self.assertFalse(adapter4.circuit_breaker.is_open(float(current_ts)))
                    self.assertEqual(len(posted_requests), 4)
            finally:
                memory.close()

    async def test_crash_after_post_before_mark_sent_aborts_on_restart_and_never_reposts(
        self,
    ) -> None:
        """模拟调用 post_comment 成功后、mark_outbound_sent 前崩溃重启：
        重启恢复将 pending -> aborted，对应审批单 -> failed(crash_uncertain)，再次审批拒重发，总发评次数严格为 1。
        """
        now_ts = 1_766_000_000
        post_calls = 0

        def _transport(request: httpx.Request) -> httpx.Response:
            nonlocal post_calls
            if "/x/v2/reply/add" in str(request.url):
                post_calls += 1
                return httpx.Response(
                    200,
                    json={"code": 0, "message": "0", "data": {"rpid": 9501}},
                )
            return httpx.Response(200, json={"code": 0, "data": {}})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "BILI_DRY_RUN=false\nRISK_KERNEL_MODE=active\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="888999")
            )
            memory = MemoryStore(root / "memory.db")
            try:
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(_transport)
                ) as http_client:
                    adapter1 = BilibiliAdapter(
                        cfg,
                        object(),
                        client=BilibiliClient(auth=auth, http_client=http_client),
                        auth=auth,
                        runtime_state_repo=memory.runtime_state,
                        approval_store=BiliApprovalStore(
                            cfg.runtime_dir / "bili_approval_queue.json",
                            clock=lambda: float(now_ts),
                        ),
                        send_delay_range=(0.0, 0.0),
                        wall_clock=lambda: float(now_ts),
                    )
                    adapter1._pending_public_tokens["bili-msg-crash-tok"] = {
                        "oid": 654321,
                        "root": 3100,
                        "parent": 3100,
                        "sender_mid": "70001",
                        "cache_key": "video:bili:BV1xx411c7mD",
                    }
                    enq = await adapter1.send_thread_reply(
                        public_token="bili-msg-crash-tok",
                        text="测试崩溃幂等防重发",
                    )
                    self.assertEqual(enq.status, "pending_approval")
                    aid = adapter1.list_pending_approvals(now_ts=now_ts)[0].approval_id

                    # 在 post_comment 已成功后、mark_outbound_sent 时抛异常模拟进程突发性崩溃
                    with (
                        mock.patch.object(
                            memory.runtime_state,
                            "mark_outbound_sent",
                            side_effect=RuntimeError("simulated crash before mark_sent"),
                        ),
                        self.assertRaises(RuntimeError),
                    ):
                        await adapter1.approve_pending_comment(aid, now_ts=now_ts)

                    self.assertEqual(post_calls, 1)
                    dangling = memory.runtime_state.get_outbound_intent(f"bili_approval:{aid}")
                    assert dangling is not None
                    self.assertIs(dangling.status, OutboundIntentStatus.PENDING)

                    # 重建适配器模拟进程重启：遗留 pending 批量置为 aborted，待审单同步置为 failed(crash_uncertain)
                    now_ts += 30
                    adapter_restarted = BilibiliAdapter(
                        cfg,
                        object(),
                        client=BilibiliClient(auth=auth, http_client=http_client),
                        auth=auth,
                        runtime_state_repo=memory.runtime_state,
                        approval_store=BiliApprovalStore(
                            cfg.runtime_dir / "bili_approval_queue.json",
                            clock=lambda: float(now_ts),
                        ),
                        send_delay_range=(0.0, 0.0),
                        wall_clock=lambda: float(now_ts),
                    )
                    recovered_intent = memory.runtime_state.get_outbound_intent(
                        f"bili_approval:{aid}"
                    )
                    assert recovered_intent is not None
                    self.assertIs(recovered_intent.status, OutboundIntentStatus.ABORTED)
                    self.assertEqual(recovered_intent.error_category, "crash_uncertain")

                    recovered_item = adapter_restarted.approval_store.get(aid, now_ts=now_ts)
                    assert recovered_item is not None
                    self.assertEqual(recovered_item.status, "failed")
                    self.assertEqual(recovered_item.failure_reason, "crash_uncertain")

                    # 再次尝试 /b站通过 <ID>：严格拒绝重发，post_comment 总调用次数恒为 1
                    now_ts += 60
                    retry_res = await adapter_restarted.approve_pending_comment(aid, now_ts=now_ts)
                    self.assertFalse(retry_res.ok)
                    self.assertEqual(retry_res.status, "already_processed")
                    self.assertEqual(retry_res.item_status, "failed")
                    self.assertEqual(post_calls, 1)
            finally:
                memory.close()

    async def test_active_mode_local_midnight_quota_reset_and_fine_grained_guardrails(
        self,
    ) -> None:
        """验证 active 模式下跨本地日历零点自动重置 15 次日配额，且内存小时/单用户细粒度护栏继续生效。"""
        now_ts = 1_767_000_000
        local_day = "2026-12-28"
        post_calls = 0

        def _transport(request: httpx.Request) -> httpx.Response:
            nonlocal post_calls
            if "/x/v2/reply/add" in str(request.url):
                post_calls += 1
                return httpx.Response(
                    200,
                    json={"code": 0, "message": "0", "data": {"rpid": 9600 + post_calls}},
                )
            return httpx.Response(200, json={"code": 0, "data": {}})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "BILI_DRY_RUN=false\nRISK_KERNEL_MODE=active\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="888999")
            )
            memory = MemoryStore(root / "memory.db")
            try:
                # 预置当日核心已用配额 15/15
                global_sid = make_risk_global_session_id("bilibili")
                memory.runtime_state.save_state(
                    ScopeRuntimeState(
                        session_id=global_sid,
                        daily_quota_date="2026-12-28",
                        daily_quota_used=15,
                        updated_at=now_ts - 120,
                    ),
                    now_ts=now_ts - 120,
                )

                limiter = SlidingWindowRateLimiter(
                    RateLimitConfig(
                        min_global_interval_seconds=45.0,
                        max_per_hour=2,
                        max_per_day=15,
                        per_user_cooldown_seconds=600.0,
                        per_user_max_per_day=3,
                        per_target_max_per_day=5,
                        per_thread_max_total=2,
                    )
                )

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(_transport)
                ) as http_client:
                    adapter = BilibiliAdapter(
                        cfg,
                        object(),
                        client=BilibiliClient(auth=auth, http_client=http_client),
                        auth=auth,
                        runtime_state_repo=memory.runtime_state,
                        rate_limiter=limiter,
                        approval_store=BiliApprovalStore(
                            cfg.runtime_dir / "bili_approval_queue.json",
                            clock=lambda: float(now_ts),
                        ),
                        send_delay_range=(0.0, 0.0),
                        wall_clock=lambda: float(now_ts),
                        local_date_fn=lambda _ts: local_day,
                    )
                    item_a = adapter.approval_store.enqueue(
                        kind="reply",
                        oid=654321,
                        root=4101,
                        parent=4101,
                        sender_mid="user_1",
                        text="当日第16条应被日配额拦截",
                        cache_key="video:bili:BV1xx411c7mD",
                        public_token="bili-thread-daycap-1",
                        now_ts=now_ts,
                    )
                    assert item_a is not None

                    # 1) 2026-12-28 当日已满 15 次 -> 核心 Reducer 拦截，审批单保持 pending
                    blocked_day = await adapter.approve_pending_comment(
                        item_a.approval_id,
                        now_ts=now_ts,
                    )
                    self.assertFalse(blocked_day.ok)
                    self.assertEqual(blocked_day.status, "rate_limited")
                    self.assertEqual(blocked_day.item_status, "pending")
                    self.assertEqual(post_calls, 0)

                    # 2) 跨过本地零点至 2026-12-29：核心日配额自动归零，重试 item_a 立即成功（1/15）
                    local_day = "2026-12-29"
                    now_ts += 600
                    ok_after_midnight = await adapter.approve_pending_comment(
                        item_a.approval_id,
                        now_ts=now_ts,
                    )
                    self.assertTrue(ok_after_midnight.ok)
                    self.assertEqual(post_calls, 1)
                    snap = adapter.get_risk_status_snapshot(now_ts=now_ts)
                    self.assertEqual(snap.daily_quota_used, 1)
                    self.assertEqual(snap.local_date, "2026-12-29")

                    # 3) 进程内单用户 600s 冷却附加护栏：过 60s（已过全局 45s 冷却，但 <600s 单用户冷却）同一用户被拦
                    now_ts += 60
                    item_same_user = adapter.approval_store.enqueue(
                        kind="reply",
                        oid=654321,
                        root=4102,
                        parent=4102,
                        sender_mid="user_1",
                        text="同用户600s冷却测试",
                        cache_key="video:bili:BV1xx411c7mD",
                        public_token="bili-thread-usercool-2",
                        now_ts=now_ts,
                    )
                    assert item_same_user is not None
                    blocked_user = await adapter.approve_pending_comment(
                        item_same_user.approval_id,
                        now_ts=now_ts,
                    )
                    self.assertFalse(blocked_user.ok)
                    self.assertEqual(blocked_user.status, "rate_limited")
                    self.assertEqual(post_calls, 1)

                    # 4) 换不同用户 user_2 发第 2 条成功（耗尽 max_per_hour=2），随后第 3 个用户 user_3 被内存小时封顶拦截
                    item_u2 = adapter.approval_store.enqueue(
                        kind="reply",
                        oid=654321,
                        root=4103,
                        parent=4103,
                        sender_mid="user_2",
                        text="不同用户正常发送",
                        cache_key="video:bili:BV1xx411c7mD",
                        public_token="bili-thread-hourcap-3",
                        now_ts=now_ts,
                    )
                    assert item_u2 is not None
                    self.assertTrue(
                        (
                            await adapter.approve_pending_comment(
                                item_u2.approval_id, now_ts=now_ts
                            )
                        ).ok
                    )
                    self.assertEqual(post_calls, 2)

                    now_ts += 60
                    item_u3 = adapter.approval_store.enqueue(
                        kind="reply",
                        oid=654321,
                        root=4104,
                        parent=4104,
                        sender_mid="user_3",
                        text="触发内存小时封顶",
                        cache_key="video:bili:BV1xx411c7mD",
                        public_token="bili-thread-hourcap-4",
                        now_ts=now_ts,
                    )
                    assert item_u3 is not None
                    blocked_hour = await adapter.approve_pending_comment(
                        item_u3.approval_id,
                        now_ts=now_ts,
                    )
                    self.assertFalse(blocked_hour.ok)
                    self.assertEqual(blocked_hour.status, "rate_limited")
                    self.assertEqual(post_calls, 2)
            finally:
                memory.close()

    async def test_shadow_mode_100_percent_parity_on_shared_dimensions(self) -> None:
        """验证 shadow 模式在共有维度（全局冷却/日封顶/单楼轮次/熔断）上平行比对一致率 100%，
        且单用户冷却等仅内存细粒度维度拦截时不产生误报差异计数。
        """
        now_ts = 1_768_000_000
        http_status = 200
        rpid_seq = 9700

        def _transport(request: httpx.Request) -> httpx.Response:
            nonlocal rpid_seq
            if "/x/v2/reply/add" in str(request.url):
                if http_status != 200:
                    return httpx.Response(http_status, text="Blocked")
                rpid_seq += 1
                return httpx.Response(
                    200,
                    json={"code": 0, "message": "0", "data": {"rpid": rpid_seq}},
                )
            return httpx.Response(200, json={"code": 0, "data": {}})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "BILI_DRY_RUN=false\nRISK_KERNEL_MODE=shadow\nBILI_THREAD_MAX_REPLIES=1\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="888999")
            )
            memory = MemoryStore(root / "memory.db")
            try:
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(_transport)
                ) as http_client:
                    adapter = BilibiliAdapter(
                        cfg,
                        object(),
                        client=BilibiliClient(auth=auth, http_client=http_client),
                        auth=auth,
                        runtime_state_repo=memory.runtime_state,
                        approval_store=BiliApprovalStore(
                            cfg.runtime_dir / "bili_approval_queue.json",
                            clock=lambda: float(now_ts),
                        ),
                        send_delay_range=(0.0, 0.0),
                        wall_clock=lambda: float(now_ts),
                        local_date_fn=lambda _ts: "2026-12-28",
                    )
                    self.assertEqual(adapter.risk_kernel_mode, "shadow")

                    it1 = adapter.approval_store.enqueue(
                        kind="reply",
                        oid=654321,
                        root=5101,
                        parent=5101,
                        sender_mid="u_shadow_1",
                        text="影子测试第一条",
                        cache_key="video:bili:BV1xx411c7mD",
                        public_token="bili-thread-shadow-1",
                        now_ts=now_ts,
                    )
                    it2_same_thread = adapter.approval_store.enqueue(
                        kind="reply",
                        oid=654321,
                        root=5101,
                        parent=5101,
                        sender_mid="u_shadow_2",
                        text="同楼超轮次测试",
                        cache_key="video:bili:BV1xx411c7mD",
                        public_token="bili-thread-shadow-1",
                        now_ts=now_ts,
                    )
                    it3_same_user = adapter.approval_store.enqueue(
                        kind="reply",
                        oid=654322,
                        root=5102,
                        parent=5102,
                        sender_mid="u_shadow_1",
                        text="同用户细粒度冷却测试",
                        cache_key="video:bili:BV1xx411c7mD",
                        public_token="bili-thread-shadow-2",
                        now_ts=now_ts,
                    )
                    it4_412 = adapter.approval_store.enqueue(
                        kind="reply",
                        oid=654323,
                        root=5103,
                        parent=5103,
                        sender_mid="u_shadow_3",
                        text="412熔断一致性测试",
                        cache_key="video:bili:BV1xx411c7mD",
                        public_token="bili-thread-shadow-3",
                        now_ts=now_ts,
                    )
                    assert (
                        it1 is not None
                        and it2_same_thread is not None
                        and it3_same_user is not None
                        and it4_412 is not None
                    )

                    # 1) 首条通过（共有维度：True == True）
                    self.assertTrue(
                        (await adapter.approve_pending_comment(it1.approval_id, now_ts=now_ts)).ok
                    )

                    # 2) +10s 内触发 45s 全局最小间隔（共有维度：False == False）
                    now_ts += 10
                    r_cool = await adapter.approve_pending_comment(
                        it4_412.approval_id, now_ts=now_ts
                    )
                    self.assertEqual(r_cool.status, "rate_limited")

                    # 3) +50s 后同楼第 2 条触发单楼轮次上限 max_thread_turns=1（共有维度：False == False）
                    now_ts += 50
                    r_thread = await adapter.approve_pending_comment(
                        it2_same_thread.approval_id,
                        now_ts=now_ts,
                    )
                    self.assertEqual(r_thread.status, "rate_limited")

                    # 4) 同用户 u_shadow_1 仅因内存 per_user_cooldown(600s) 被拦（共有维度均为 True == True，0 误报）
                    r_user = await adapter.approve_pending_comment(
                        it3_same_user.approval_id,
                        now_ts=now_ts,
                    )
                    self.assertEqual(r_user.status, "rate_limited")

                    # 5) 触发 HTTP 412 熔断后，两者均进入 breaker_open（共有维度：False == False）
                    http_status = 412
                    r_412 = await adapter.approve_pending_comment(
                        it4_412.approval_id, now_ts=now_ts
                    )
                    self.assertEqual(r_412.status, "http_412")

                    now_ts += 60
                    r_after_412 = await adapter.approve_pending_comment(
                        it3_same_user.approval_id,
                        now_ts=now_ts,
                    )
                    self.assertEqual(r_after_412.status, "breaker_open")

                    self.assertEqual(adapter.shadow_compare_count, 6)
                    self.assertEqual(adapter.shadow_diff_count, 0)
            finally:
                memory.close()

    async def test_active_mode_live_without_runtime_state_repo_fails_closed(self) -> None:
        """active 实弹模式缺失 runtime_state_repo 时严格 fail-closed：拒绝入队与发评，post_comment 调用 0 次。"""
        now_ts = 1_768_000_000
        post_calls = 0

        def _transport(request: httpx.Request) -> httpx.Response:
            nonlocal post_calls
            if "/x/v2/reply/add" in str(request.url):
                post_calls += 1
                return httpx.Response(
                    200,
                    json={"code": 0, "message": "0", "data": {"rpid": 9901}},
                )
            return httpx.Response(200, json={"code": 0, "data": {}})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "BILI_DRY_RUN=false\nRISK_KERNEL_MODE=active\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="888999")
            )

            async with httpx.AsyncClient(transport=httpx.MockTransport(_transport)) as http_client:
                adapter = BilibiliAdapter(
                    cfg,
                    object(),
                    client=BilibiliClient(auth=auth, http_client=http_client),
                    auth=auth,
                    runtime_state_repo=None,
                    approval_store=BiliApprovalStore(
                        cfg.runtime_dir / "bili_approval_queue.json",
                        clock=lambda: float(now_ts),
                    ),
                    send_delay_range=(0.0, 0.0),
                    wall_clock=lambda: float(now_ts),
                )
                self.assertEqual(adapter.risk_kernel_mode, "active")
                self.assertIsNone(adapter.runtime_state_repo)

                # 1) 实弹入队前门禁直接拒绝，返回结构化 BiliSendResult(False, "rejected")
                adapter._pending_public_tokens["bili-msg-norepo"] = {
                    "oid": 654321,
                    "root": 4201,
                    "parent": 4201,
                    "sender_mid": "70001",
                    "cache_key": "video:bili:BV1xx411c7mD",
                }
                send_res = await adapter.send_thread_reply(
                    public_token="bili-msg-norepo",
                    text="缺少持久化仓库时不得发评",
                )
                self.assertEqual(send_res, BiliSendResult(False, "rejected"))
                self.assertEqual(adapter.list_pending_approvals(now_ts=now_ts), [])

                # 2) 即便审批队列中已有 pending 草稿，审批实弹发评也严格 fail-closed，0 次调用 post_comment
                queued = adapter.approval_store.enqueue(
                    kind="reply",
                    oid=654321,
                    root=4201,
                    parent=4201,
                    sender_mid="70001",
                    text="预置待审草稿也不得绕过幂等发评",
                    cache_key="video:bili:BV1xx411c7mD",
                    public_token="bili-msg-norepo-approve",
                    now_ts=now_ts,
                )
                assert queued is not None
                approve_res = await adapter.approve_pending_comment(
                    queued.approval_id,
                    now_ts=now_ts,
                )
                self.assertFalse(approve_res.ok)
                self.assertEqual(approve_res.status, "failed")
                self.assertEqual(approve_res.item_status, "pending")
                self.assertEqual(post_calls, 0)

                # 3) 切换为演练模式（dry_run=True）时，不依赖持久化仓库的既有演练契约保持不变
                env_path.write_text(
                    "BILI_DRY_RUN=true\nRISK_KERNEL_MODE=active\n",
                    encoding="utf-8",
                )
                adapter.cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
                adapter._pending_public_tokens["bili-msg-dryrun-ok"] = {
                    "oid": 654321,
                    "root": 4202,
                    "parent": 4202,
                    "sender_mid": "70002",
                    "cache_key": "video:bili:BV1xx411c7mD",
                }
                dry_res = await adapter.send_thread_reply(
                    public_token="bili-msg-dryrun-ok",
                    text="演练模式继续放行",
                )
                self.assertTrue(dry_res.ok)
                self.assertEqual(dry_res.status, "dry_run")
                self.assertEqual(post_calls, 0)


if __name__ == "__main__":
    unittest.main()
