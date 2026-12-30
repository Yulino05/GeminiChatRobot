"""公域风控内核（active 接管）、出站幂等崩溃恢复与跨重启持久熔断离线串联测试。"""

from __future__ import annotations

import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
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
from tests.support import make_test_env


class _AutoReplyPublicBrain:
    """串联测试用轻量核心桩：接收规范化公域入站消息后直接经适配器统一发评入口回帖。"""

    def __init__(self, memory: MemoryStore) -> None:
        self.memory = memory
        self.incoming: list[Any] = []
        self.reply_text: str = "这段工程电容细节讲得很清楚喵~"

    def register_adapter(self, adapter: Any) -> None:
        del adapter

    async def handle_incoming(self, incoming: Any, adapter: Any) -> None:
        self.incoming.append(incoming)
        await adapter.send_text(
            target_id=incoming.target_id,
            text=self.reply_text,
            is_private=False,
            reply_message_id=incoming.reply_message_id,
        )


def _at_feed_item(
    *,
    item_id: int,
    at_time: int,
    mid: int,
    nickname: str,
    source_id: int,
    content: str,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "at_time": at_time,
        "user": {"mid": mid, "nickname": nickname},
        "item": {
            "type": "reply",
            "business_id": 1,
            "subject_id": 654321,
            "root_id": 0,
            "source_id": source_id,
            "target_id": 0,
            "source_content": content,
            "root_reply_content": "",
            "title": "工程实测",
            "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
        },
    }


def _reply_feed_item(
    *,
    item_id: int,
    reply_time: int,
    mid: int,
    nickname: str,
    root_id: int,
    source_id: int,
    target_id: int,
    content: str,
    root_content: str,
    target_content: str,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "reply_time": reply_time,
        "user": {"mid": mid, "nickname": nickname},
        "item": {
            "type": "reply",
            "business_id": 1,
            "subject_id": 654321,
            "root_id": root_id,
            "source_id": source_id,
            "target_id": target_id,
            "source_content": content,
            "root_reply_content": root_content,
            "target_reply_content": target_content,
            "title": "工程实测",
            "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
        },
    }


@dataclass
class _BiliRiskHarness:
    root: Path
    env_path: Path
    cfg: Settings
    auth: BiliAuthManager
    memory: MemoryStore
    brain: _AutoReplyPublicBrain
    http_client: httpx.AsyncClient
    now_ts: int
    local_date: str = "2026-12-28"
    next_http_status: int = 200
    next_rpid: int = 8000
    at_feed_items: list[dict[str, Any]] = field(default_factory=list)
    reply_feed_items: list[dict[str, Any]] = field(default_factory=list)
    posted_requests: list[dict[str, str]] = field(default_factory=list)
    owner_alerts: list[str] = field(default_factory=list)

    def make_adapter(
        self,
        *,
        use_brain: bool = True,
        attach_repo: bool = True,
        rate_limiter: SlidingWindowRateLimiter | None = None,
    ) -> BilibiliAdapter:
        kwargs: dict[str, Any] = {
            "client": BilibiliClient(auth=self.auth, http_client=self.http_client),
            "auth": self.auth,
            "thread_store": BiliThreadStore(self.cfg.runtime_dir / "bili_thread_store.json"),
            "approval_store": BiliApprovalStore(
                self.cfg.runtime_dir / "bili_approval_queue.json",
                clock=lambda: float(self.now_ts),
            ),
            "dedup_store": ProcessedEventStore(self.cfg.runtime_dir / "bili_processed_events.json"),
            "provocation_filter": ProvocationFilter(PROVOCATION_RULES_PATH),
            "on_risk_alert": self.owner_alerts.append,
            "send_delay_range": (0.0, 0.0),
            "wall_clock": lambda: float(self.now_ts),
            "local_date_fn": lambda _ts: self.local_date,
        }
        if rate_limiter is not None:
            kwargs["rate_limiter"] = rate_limiter
        if not use_brain:
            kwargs["runtime_state_repo"] = self.memory.runtime_state if attach_repo else None
            return BilibiliAdapter(self.cfg, object(), **kwargs)
        return BilibiliAdapter(self.cfg, self.brain, **kwargs)


class TestBiliPublicRiskKernel(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def _risk_harness(
        self,
        *,
        now_ts: int,
        local_date: str = "2026-12-28",
        base_rpid: int = 8000,
        extra_env_lines: tuple[str, ...] = (
            "ENABLE_BILIBILI_ADAPTER=true",
            "BILI_COMMENT_MODE=reply_and_at",
            "BILI_DRY_RUN=false",
            "BILI_THREAD_MAX_REPLIES=2",
            "BILI_ALLOWED_VIDEO_OIDS=BV1xx411c7mD,654321",
        ),
    ) -> AsyncIterator[_BiliRiskHarness]:
        with make_test_env() as env:
            env_path = env.root / ".env"
            env_path.write_text("\n".join(extra_env_lines) + "\n", encoding="utf-8")
            cfg = Settings(
                env_path=env_path,
                runtime_dir=env.root / "runtime",
                provocation_rules_path=PROVOCATION_RULES_PATH,
            )
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s_tok", bili_jct="c_tok", dede_user_id="888999")
            )
            brain = _AutoReplyPublicBrain(env.store)
            harness_ref: list[_BiliRiskHarness] = []

            def _transport(request: httpx.Request) -> httpx.Response:
                h = harness_ref[0]
                url_str = str(request.url)
                if "/x/msgfeed/at" in url_str:
                    return httpx.Response(
                        200,
                        json={"code": 0, "data": {"items": list(h.at_feed_items)}},
                    )
                if "/x/msgfeed/reply" in url_str:
                    return httpx.Response(
                        200,
                        json={"code": 0, "data": {"items": list(h.reply_feed_items)}},
                    )
                if "/x/v2/reply/add" in url_str:
                    parsed = {
                        k: v[0] if v else ""
                        for k, v in parse_qs(request.content.decode("utf-8")).items()
                    }
                    h.posted_requests.append(parsed)
                    if h.next_http_status != 200:
                        return httpx.Response(h.next_http_status, text="Risk Blocked")
                    h.next_rpid += 1
                    return httpx.Response(
                        200,
                        json={"code": 0, "message": "0", "data": {"rpid": h.next_rpid}},
                    )
                return httpx.Response(200, json={"code": 0, "data": {}})

            async with httpx.AsyncClient(transport=httpx.MockTransport(_transport)) as http_client:
                harness = _BiliRiskHarness(
                    root=env.root,
                    env_path=env_path,
                    cfg=cfg,
                    auth=auth,
                    memory=env.store,
                    brain=brain,
                    http_client=http_client,
                    now_ts=now_ts,
                    local_date=local_date,
                    next_rpid=base_rpid,
                )
                harness_ref.append(harness)
                yield harness

    async def test_active_closed_loop_enforces_approval_state_and_thread_turn_cap_across_restarts(
        self,
    ) -> None:
        async with self._risk_harness(now_ts=1_765_000_000) as h:
            self.assertEqual(h.memory.db.schema_version, LATEST_SCHEMA_VERSION)
            self.assertGreaterEqual(LATEST_SCHEMA_VERSION, 6)
            adapter1 = h.make_adapter()

            h.at_feed_items.append(
                _at_feed_item(
                    item_id=101,
                    at_time=h.now_ts,
                    mid=50001,
                    nickname="友善舰长",
                    source_id=5001,
                    content="@暮暮 这个电容分配方案怎么看？",
                )
            )
            self.assertEqual(await adapter1.poll_once(), 1)
            self.assertEqual(len(h.brain.incoming), 1)
            thread_sid = h.brain.incoming[0].session_id
            thread_token = h.brain.incoming[0].target_id
            self.assertTrue(thread_sid.startswith("bilibili:thread:bili-msg-"))
            self.assertNotIn("654321", thread_sid)
            self.assertEqual(h.posted_requests, [])
            self.assertEqual(h.memory.runtime_state.list_outbound_intents(), [])

            pending1 = adapter1.list_pending_approvals(now_ts=h.now_ts)
            self.assertEqual(len(pending1), 1)
            aid_1 = pending1[0].approval_id
            self.assertEqual(pending1[0].public_token, thread_token)

            h.now_ts += 10
            adapter2 = h.make_adapter()
            res_1 = await adapter2.approve_pending_comment(aid_1, now_ts=h.now_ts)
            self.assertTrue(res_1.ok)
            self.assertEqual(res_1.status, "sent")
            self.assertEqual(res_1.external_id, "8001")
            self.assertEqual(len(h.posted_requests), 1)

            intent_1 = h.memory.runtime_state.get_outbound_intent(f"bili_approval:{aid_1}")
            self.assertIsNotNone(intent_1)
            assert intent_1 is not None
            self.assertIs(intent_1.status, OutboundIntentStatus.SENT)
            self.assertEqual(intent_1.session_id, thread_sid)
            self.assertEqual(intent_1.external_ref, "8001")

            g_state, t_state = h.memory.runtime_state.get_risk_states(
                make_risk_global_session_id("bilibili"),
                thread_sid,
            )
            assert t_state is not None
            self.assertEqual(g_state.daily_quota_used, 1)
            self.assertEqual(g_state.daily_quota_date, "2026-12-28")
            self.assertEqual(g_state.cooldown_until_ts, h.now_ts + 45)
            self.assertEqual(t_state.thread_turns_used, 1)

            h.now_ts += 60
            h.at_feed_items.clear()
            h.reply_feed_items.append(
                _reply_feed_item(
                    item_id=102,
                    reply_time=h.now_ts,
                    mid=50002,
                    nickname="路人乙",
                    root_id=5001,
                    source_id=5002,
                    target_id=8001,
                    content="护盾电容优先级呢？",
                    root_content="@暮暮 这个电容分配方案怎么看？",
                    target_content=h.brain.reply_text,
                )
            )
            self.assertEqual(await adapter2.poll_once(), 1)
            self.assertEqual(len(h.brain.incoming), 2)
            self.assertEqual(h.brain.incoming[1].session_id, thread_sid)
            aid_2 = adapter2.list_pending_approvals(now_ts=h.now_ts)[0].approval_id

            res_2 = await adapter2.approve_pending_comment(aid_2, now_ts=h.now_ts)
            self.assertTrue(res_2.ok)
            self.assertEqual(len(h.posted_requests), 2)
            _, t_state_after_2 = h.memory.runtime_state.get_risk_states(
                make_risk_global_session_id("bilibili"),
                thread_sid,
            )
            assert t_state_after_2 is not None
            self.assertEqual(t_state_after_2.thread_turns_used, 2)

            h.now_ts += 60
            adapter3 = h.make_adapter()
            h.reply_feed_items[:] = [
                _reply_feed_item(
                    item_id=103,
                    reply_time=h.now_ts,
                    mid=50003,
                    nickname="路人丙",
                    root_id=5001,
                    source_id=5003,
                    target_id=8002,
                    content="那武器电容还要留多少？",
                    root_content="@暮暮 这个电容分配方案怎么看？",
                    target_content=h.brain.reply_text,
                )
            ]
            self.assertEqual(await adapter3.poll_once(), 1)
            self.assertEqual(h.brain.incoming[2].session_id, thread_sid)
            self.assertEqual(adapter3.list_pending_approvals(now_ts=h.now_ts), [])
            self.assertEqual(len(h.posted_requests), 2)

    async def test_http_412_trips_persistent_breaker_across_restart_and_recovers_after_cooldown(
        self,
    ) -> None:
        async with self._risk_harness(now_ts=1_765_000_130) as h:
            adapter1 = h.make_adapter()
            h.at_feed_items[:] = [
                _at_feed_item(
                    item_id=104,
                    at_time=h.now_ts,
                    mid=50004,
                    nickname="新楼观众",
                    source_id=6001,
                    content="@暮暮 新楼请教一下跃迁油耗",
                )
            ]
            self.assertEqual(await adapter1.poll_once(), 1)
            pending_new = adapter1.list_pending_approvals(now_ts=h.now_ts)
            self.assertEqual(len(pending_new), 1)
            aid_412 = pending_new[0].approval_id

            h.next_http_status = 412
            trip_ts = h.now_ts + 5
            h.now_ts = trip_ts
            res_412 = await adapter1.approve_pending_comment(aid_412, now_ts=h.now_ts)
            self.assertFalse(res_412.ok)
            self.assertEqual(res_412.status, "http_412")
            self.assertEqual(len(h.posted_requests), 1)
            self.assertTrue(adapter1.circuit_breaker.is_open(float(h.now_ts)))

            intent_412 = h.memory.runtime_state.get_outbound_intent(f"bili_approval:{aid_412}")
            assert intent_412 is not None
            self.assertIs(intent_412.status, OutboundIntentStatus.FAILED)
            self.assertEqual(intent_412.error_category, "http_412")

            h.now_ts = trip_ts + 1200
            h.next_http_status = 200
            adapter2 = h.make_adapter()
            self.assertTrue(adapter2.circuit_breaker.is_open(float(h.now_ts)))
            self.assertAlmostEqual(
                adapter2.circuit_breaker.remaining_seconds(float(h.now_ts)),
                20400.0,
            )

            blocked_send = await adapter2.send_thread_reply(
                public_token="bili-msg-any",
                text="熔断期内草稿",
            )
            self.assertEqual(blocked_send, BiliSendResult(False, "breaker_open"))

            queued_for_retry = adapter2.approval_store.enqueue(
                kind="reply",
                oid=654321,
                root=7001,
                parent=7001,
                sender_mid="50005",
                text="熔断解除后再发的草稿",
                cache_key="video:bili:BV1xx411c7mD",
                public_token="bili-thread-retry-after-breaker",
                now_ts=h.now_ts,
            )
            assert queued_for_retry is not None
            retry_blocked = await adapter2.approve_pending_comment(
                queued_for_retry.approval_id,
                now_ts=h.now_ts,
            )
            self.assertFalse(retry_blocked.ok)
            self.assertEqual(retry_blocked.status, "breaker_open")
            self.assertEqual(retry_blocked.item_status, "pending")
            self.assertIsNone(
                h.memory.runtime_state.get_outbound_intent(
                    f"bili_approval:{queued_for_retry.approval_id}"
                )
            )
            self.assertEqual(len(h.posted_requests), 1)

            h.now_ts = trip_ts + 21601
            retry_ok = await adapter2.approve_pending_comment(
                queued_for_retry.approval_id,
                now_ts=h.now_ts,
            )
            self.assertTrue(retry_ok.ok)
            self.assertEqual(retry_ok.status, "sent")
            self.assertFalse(adapter2.circuit_breaker.is_open(float(h.now_ts)))
            self.assertEqual(len(h.posted_requests), 2)

    async def test_crash_after_post_before_mark_sent_aborts_on_restart_and_never_reposts(
        self,
    ) -> None:
        async with self._risk_harness(
            now_ts=1_766_000_000,
            base_rpid=9500,
            extra_env_lines=("BILI_DRY_RUN=false",),
        ) as h:
            adapter1 = h.make_adapter(use_brain=False)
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
            aid = adapter1.list_pending_approvals(now_ts=h.now_ts)[0].approval_id

            with (
                mock.patch.object(
                    h.memory.runtime_state,
                    "mark_outbound_sent",
                    side_effect=RuntimeError("simulated crash before mark_sent"),
                ),
                self.assertRaises(RuntimeError),
            ):
                await adapter1.approve_pending_comment(aid, now_ts=h.now_ts)

            self.assertEqual(len(h.posted_requests), 1)
            dangling = h.memory.runtime_state.get_outbound_intent(f"bili_approval:{aid}")
            assert dangling is not None
            self.assertIs(dangling.status, OutboundIntentStatus.PENDING)

            h.now_ts += 30
            adapter_restarted = h.make_adapter(use_brain=False)
            recovered_intent = h.memory.runtime_state.get_outbound_intent(f"bili_approval:{aid}")
            assert recovered_intent is not None
            self.assertIs(recovered_intent.status, OutboundIntentStatus.ABORTED)
            self.assertEqual(recovered_intent.error_category, "crash_uncertain")

            recovered_item = adapter_restarted.approval_store.get(aid, now_ts=h.now_ts)
            assert recovered_item is not None
            self.assertEqual(recovered_item.status, "failed")
            self.assertEqual(recovered_item.failure_reason, "crash_uncertain")

            h.now_ts += 60
            retry_res = await adapter_restarted.approve_pending_comment(aid, now_ts=h.now_ts)
            self.assertFalse(retry_res.ok)
            self.assertEqual(retry_res.status, "already_processed")
            self.assertEqual(retry_res.item_status, "failed")
            self.assertEqual(len(h.posted_requests), 1)

    async def test_active_mode_daily_quota_blocks_then_resets_across_local_midnight(
        self,
    ) -> None:
        async with self._risk_harness(
            now_ts=1_767_000_000,
            base_rpid=9600,
            extra_env_lines=("BILI_DRY_RUN=false",),
        ) as h:
            global_sid = make_risk_global_session_id("bilibili")
            h.memory.runtime_state.save_state(
                ScopeRuntimeState(
                    session_id=global_sid,
                    daily_quota_date="2026-12-28",
                    daily_quota_used=15,
                    updated_at=h.now_ts - 120,
                ),
                now_ts=h.now_ts - 120,
            )
            adapter = h.make_adapter(use_brain=False)
            item_a = adapter.approval_store.enqueue(
                kind="reply",
                oid=654321,
                root=4101,
                parent=4101,
                sender_mid="user_1",
                text="当日第16条应被日配额拦截",
                cache_key="video:bili:BV1xx411c7mD",
                public_token="bili-thread-daycap-1",
                now_ts=h.now_ts,
            )
            assert item_a is not None

            blocked_day = await adapter.approve_pending_comment(item_a.approval_id, now_ts=h.now_ts)
            self.assertFalse(blocked_day.ok)
            self.assertEqual(blocked_day.status, "rate_limited")
            self.assertEqual(blocked_day.item_status, "pending")
            self.assertEqual(len(h.posted_requests), 0)

            h.local_date = "2026-12-29"
            h.now_ts += 600
            ok_after_midnight = await adapter.approve_pending_comment(
                item_a.approval_id,
                now_ts=h.now_ts,
            )
            self.assertTrue(ok_after_midnight.ok)
            self.assertEqual(len(h.posted_requests), 1)
            snap = adapter.get_risk_status_snapshot(now_ts=h.now_ts)
            self.assertEqual(snap.daily_quota_used, 1)
            self.assertEqual(snap.local_date, "2026-12-29")

    async def test_active_mode_enforces_in_memory_per_user_cooldown_and_hourly_cap(self) -> None:
        async with self._risk_harness(
            now_ts=1_767_000_600,
            local_date="2026-12-29",
            base_rpid=9600,
            extra_env_lines=("BILI_DRY_RUN=false",),
        ) as h:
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
            adapter = h.make_adapter(use_brain=False, rate_limiter=limiter)

            def _enqueue(root_id: int, sender_mid: str, token: str, text: str) -> str:
                item = adapter.approval_store.enqueue(
                    kind="reply",
                    oid=654321,
                    root=root_id,
                    parent=root_id,
                    sender_mid=sender_mid,
                    text=text,
                    cache_key="video:bili:BV1xx411c7mD",
                    public_token=token,
                    now_ts=h.now_ts,
                )
                assert item is not None
                return item.approval_id

            aid_1 = _enqueue(4101, "user_1", "bili-thread-u1-1", "首条发送")
            self.assertTrue((await adapter.approve_pending_comment(aid_1, now_ts=h.now_ts)).ok)
            self.assertEqual(len(h.posted_requests), 1)

            h.now_ts += 60
            aid_same_user = _enqueue(4102, "user_1", "bili-thread-usercool-2", "同用户600s冷却测试")
            blocked_user = await adapter.approve_pending_comment(aid_same_user, now_ts=h.now_ts)
            self.assertFalse(blocked_user.ok)
            self.assertEqual(blocked_user.status, "rate_limited")
            self.assertEqual(len(h.posted_requests), 1)

            aid_u2 = _enqueue(4103, "user_2", "bili-thread-hourcap-3", "不同用户正常发送")
            self.assertTrue((await adapter.approve_pending_comment(aid_u2, now_ts=h.now_ts)).ok)
            self.assertEqual(len(h.posted_requests), 2)

            h.now_ts += 60
            aid_u3 = _enqueue(4104, "user_3", "bili-thread-hourcap-4", "触发内存小时封顶")
            blocked_hour = await adapter.approve_pending_comment(aid_u3, now_ts=h.now_ts)
            self.assertFalse(blocked_hour.ok)
            self.assertEqual(blocked_hour.status, "rate_limited")
            self.assertEqual(len(h.posted_requests), 2)

    async def test_active_mode_live_without_runtime_state_repo_fails_closed(self) -> None:
        async with self._risk_harness(
            now_ts=1_768_000_000,
            base_rpid=9900,
            extra_env_lines=("BILI_DRY_RUN=false",),
        ) as h:
            adapter = h.make_adapter(use_brain=False, attach_repo=False)
            self.assertIsNone(adapter.runtime_state_repo)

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
            self.assertEqual(adapter.list_pending_approvals(now_ts=h.now_ts), [])

            queued = adapter.approval_store.enqueue(
                kind="reply",
                oid=654321,
                root=4201,
                parent=4201,
                sender_mid="70001",
                text="预置待审草稿也不得绕过幂等发评",
                cache_key="video:bili:BV1xx411c7mD",
                public_token="bili-msg-norepo-approve",
                now_ts=h.now_ts,
            )
            assert queued is not None
            approve_res = await adapter.approve_pending_comment(queued.approval_id, now_ts=h.now_ts)
            self.assertFalse(approve_res.ok)
            self.assertEqual(approve_res.status, "failed")
            self.assertEqual(approve_res.item_status, "pending")
            self.assertEqual(len(h.posted_requests), 0)

            h.env_path.write_text("BILI_DRY_RUN=true\n", encoding="utf-8")
            adapter.cfg = Settings(env_path=h.env_path, runtime_dir=h.root / "runtime")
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
            self.assertEqual(len(h.posted_requests), 0)


if __name__ == "__main__":
    unittest.main()
