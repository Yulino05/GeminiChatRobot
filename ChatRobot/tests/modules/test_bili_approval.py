"""v0.6.1 Phase 5 离线单元测试：B 站真实发评人工审批队列、管理员指令、重入保护与分层隔离。"""

from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx

import tests  # noqa: F401
from actions import ActionRegistry
from adapters.bilibili import (
    DEFAULT_APPROVAL_TTL_SECONDS,
    MAX_PENDING_APPROVALS,
    BiliApprovalStore,
    BilibiliAdapter,
    BiliSendResult,
)
from adapters.common import RateLimitConfig, SlidingWindowRateLimiter
from core.commands import CommandContext, CommandHandler
from core.config import Settings
from core.content_assets import (
    CatchphraseManager,
    FoodLexiconManager,
    MemeManager,
    StickerManager,
)
from core.identifiers import ExternalMessageId, ExternalMessageIdInput, SessionId
from core.memory import MemoryStore
from core.pacing import DynamicInterjectionTracker, MessageDebouncer
from integrations.bilibili import BiliAuthManager, BilibiliClient, BiliCredentials
from skills import SkillRegistry

CHATROBOT_ROOT = Path(__file__).resolve().parents[2]


class _StubBrain:
    def register_adapter(self, adapter: Any) -> None:
        return None


def _build_mock_bili_http_handler(
    *,
    post_requests: list[dict[str, str]],
    next_rpid_start: int = 8100,
    reply_http_status: int = 200,
    reply_api_code: int = 0,
) -> Any:
    counter = next_rpid_start

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal counter
        url_str = str(request.url)
        if "/x/v2/reply/add" in url_str:
            parsed = {
                key: vals[0] if vals else ""
                for key, vals in parse_qs(request.content.decode("utf-8")).items()
            }
            post_requests.append(parsed)
            if reply_http_status != 200:
                return httpx.Response(reply_http_status, text="Risk Blocked")
            if reply_api_code != 0:
                return httpx.Response(
                    200,
                    json={"code": reply_api_code, "message": "api error", "data": {}},
                )
            counter += 1
            return httpx.Response(
                200,
                json={"code": 0, "message": "0", "data": {"rpid": counter}},
            )
        if "/x/web-interface/view" in url_str:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "bvid": "BV1xx411c7mD",
                        "aid": 654321,
                        "cid": 111,
                        "title": "星际公民工程实测",
                        "desc": "实测简介",
                        "duration": 180,
                        "owner": {"name": "测试UP"},
                    },
                },
            )
        if "/x/space/acc/info" in url_str:
            return httpx.Response(
                200,
                json={"code": 0, "data": {"name": "公开主公"}},
            )
        return httpx.Response(200, json={"code": 0, "data": {}})

    return _handler


def _build_command_handler(
    *,
    cfg: Settings,
    memory: MemoryStore,
    bili_adapter: BilibiliAdapter,
    replies: list[str],
) -> CommandHandler:
    async def _send_text(
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        replies.append(text)
        return str(len(replies))

    async def _noop_debounce(session_id: SessionId, items: list[Any]) -> None:
        return None

    stub_dep: Any = SimpleNamespace()
    muted_sessions: set[SessionId] = set()
    return CommandHandler(
        cfg=cfg,
        memory=memory,
        llm=stub_dep,
        skills=SkillRegistry(),
        stickers=StickerManager(cfg.stickers_dir),
        catchphrases=CatchphraseManager(cfg.catchphrases_path),
        memes=MemeManager(cfg.memes_path),
        interjection=DynamicInterjectionTracker(),
        debouncer=MessageDebouncer(on_flush=_noop_debounce, get_delay=lambda: 0.0),
        actions=ActionRegistry(),
        growth=stub_dep,
        owner_memory=stub_dep,
        changelog=stub_dep,
        muted_sessions=muted_sessions,
        send_text=_send_text,
        get_runtime_stats=lambda: (0, 0),
        on_reply_increment=lambda: None,
        foods=FoodLexiconManager(cfg.foods_path),
        get_adapter=lambda name: bili_adapter if name == "bilibili" else None,
    )


class TestBiliManualApprovalPhase5(unittest.IsolatedAsyncioTestCase):
    def test_approval_config_defaults_clamping_hot_reload_and_platform_snapshot(self) -> None:
        env_example = (CHATROBOT_ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("BILI_APPROVAL_TTL_SECONDS=21600", env_example)
        self.assertNotIn("RISK_KERNEL_MODE", env_example)

        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("RISK_KERNEL_MODE=shadow\n", encoding="utf-8")
            cfg = Settings(env_path=env_path, runtime_dir=Path(td) / "runtime")
            self.assertFalse(hasattr(cfg, "risk_kernel_mode"))
            self.assertFalse(hasattr(cfg.platform_config, "risk_kernel_mode"))
            self.assertEqual(cfg.bili_approval_ttl_seconds, DEFAULT_APPROVAL_TTL_SECONDS)
            self.assertEqual(cfg.platform_config.bili_approval_ttl_seconds, 21600)
            self.assertEqual(
                cfg.platform_config.bili_auto_browse_startup_grace_seconds,
                1800,
            )

            cfg.update_env_key("BILI_APPROVAL_TTL_SECONDS", "120")
            cfg.update_env_key("BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS", "900")
            self.assertEqual(cfg.bili_approval_ttl_seconds, 600)
            self.assertEqual(cfg.platform_config.bili_approval_ttl_seconds, 600)
            self.assertEqual(
                cfg.platform_config.bili_auto_browse_startup_grace_seconds,
                900,
            )

            cfg.update_env_key("BILI_APPROVAL_TTL_SECONDS", "999999")
            self.assertEqual(cfg.bili_approval_ttl_seconds, 172800)
            self.assertEqual(cfg.platform_config.bili_approval_ttl_seconds, 172800)

    async def test_dry_run_false_enqueues_both_paths_without_posting_or_leaking_secrets(
        self,
    ) -> None:
        post_requests: list[dict[str, str]] = []
        owner_notifications: list[str] = []

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "ENABLE_BILIBILI_ADAPTER=true",
                        "BILI_COMMENT_MODE=reply_and_at",
                        "BILI_DRY_RUN=false",
                        "BILI_OWNER_UID=900001",
                        "BILI_ALLOWED_VIDEO_OIDS=BV1xx411c7mD,654321",
                        "BILI_APPROVAL_TTL_SECONDS=3600",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(
                    sessdata="SECRET_SESS_TOKEN_123",
                    bili_jct="SECRET_CSRF_TOKEN_456",
                    dede_user_id="888777666",
                    refresh_token="SECRET_REFRESH_TOKEN_789",
                )
            )
            memory = MemoryStore(root / "memory.db")
            limiter = SlidingWindowRateLimiter(
                RateLimitConfig(
                    min_global_interval_seconds=0,
                    max_per_hour=5,
                    max_per_day=15,
                    per_user_cooldown_seconds=0,
                    per_user_max_per_day=3,
                    per_target_max_per_day=3,
                    per_thread_max_total=2,
                )
            )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    _build_mock_bili_http_handler(post_requests=post_requests)
                )
            ) as http_client:
                bili_client = BilibiliClient(auth=auth, http_client=http_client)
                adapter = BilibiliAdapter(
                    cfg,
                    _StubBrain(),
                    client=bili_client,
                    auth=auth,
                    runtime_state_repo=memory.runtime_state,
                    rate_limiter=limiter,
                    on_risk_alert=lambda msg: owner_notifications.append(msg),
                    send_delay_range=(0.0, 0.0),
                )

                # 路径一：评论线程回复（_send_text_unlocked）
                adapter._pending_public_tokens["bili-msg-reply-token"] = {
                    "oid": 654321,
                    "root": 3001,
                    "parent": 3002,
                    "sender_mid": "765432109",
                    "cache_key": "video:bili:BV1xx411c7mD",
                }
                reply_res = await adapter.send_thread_reply(
                    public_token="bili-msg-reply-token",
                    text="这是线程回复待审草稿",
                )
                self.assertEqual(reply_res, BiliSendResult(False, "pending_approval"))
                self.assertEqual(len(post_requests), 0)
                self.assertEqual(limiter.quota_summary()["remaining_hour"], 5)

                # 路径二：自主浏览主评论（maybe_comment_on_browsed_video）
                report = SimpleNamespace(
                    source_platform="bili",
                    source_id="BV1xx411c7mD",
                    cache_key="video:bili:BV1xx411c7mD",
                    title="星际公民工程实测",
                    summary="工程电容分配非常有讲究",
                )
                main_res = await adapter.maybe_comment_on_browsed_video(report)
                self.assertEqual(main_res, BiliSendResult(False, "pending_approval"))
                self.assertEqual(len(post_requests), 0)
                self.assertEqual(limiter.quota_summary()["remaining_hour"], 5)

                pending = adapter.list_pending_approvals()
                self.assertEqual(len(pending), 2)
                self.assertEqual(pending[0].kind, "reply")
                self.assertEqual(pending[0].public_token, "bili-msg-reply-token")
                self.assertEqual(pending[1].kind, "main_comment")
                self.assertTrue(pending[1].public_token.startswith("bili-thread-"))
                self.assertNotIn("654321", pending[1].public_token)
                self.assertTrue((root / "runtime" / "bili_approval_queue.json").exists())

                # 通知文本必须含审批 ID、目标提示与预览，严禁泄漏 Cookie/凭证与非主人用户 ID
                self.assertEqual(len(owner_notifications), 2)
                self.assertIn(pending[0].approval_id, owner_notifications[0])
                self.assertIn("BV1xx411c7mD", owner_notifications[0])
                self.assertIn("这是线程回复待审草稿", owner_notifications[0])
                self.assertIn(pending[1].approval_id, owner_notifications[1])
                self.assertIn("星际公民工程实测", owner_notifications[1])
                for notif_text in owner_notifications:
                    for forbidden in (
                        "SECRET_SESS_TOKEN_123",
                        "SECRET_CSRF_TOKEN_456",
                        "SECRET_REFRESH_TOKEN_789",
                        "888777666",
                        "765432109",
                    ):
                        self.assertNotIn(forbidden, notif_text)

            memory.close()

    async def test_dry_run_true_bypasses_approval_queue_unchanged(self) -> None:
        post_requests: list[dict[str, str]] = []
        alerts: list[str] = []

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "ENABLE_BILIBILI_ADAPTER=true",
                        "BILI_COMMENT_MODE=reply_and_at",
                        "BILI_DRY_RUN=true",
                        "BILI_OWNER_UID=900001",
                        "BILI_ALLOWED_VIDEO_OIDS=BV1xx411c7mD",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="888999")
            )
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    _build_mock_bili_http_handler(post_requests=post_requests)
                )
            ) as http_client:
                bili_client = BilibiliClient(auth=auth, http_client=http_client)
                adapter = BilibiliAdapter(
                    cfg,
                    _StubBrain(),
                    client=bili_client,
                    auth=auth,
                    on_risk_alert=lambda msg: alerts.append(msg),
                    send_delay_range=(0.0, 0.0),
                )
                adapter._pending_public_tokens["bili-msg-dry"] = {
                    "oid": 654321,
                    "root": 10,
                    "parent": 10,
                    "sender_mid": "5001",
                    "cache_key": "video:bili:BV1xx411c7mD",
                }
                dry_reply = await adapter.send_thread_reply(
                    public_token="bili-msg-dry",
                    text="演练回复保持原样",
                )
                self.assertTrue(dry_reply.ok)
                self.assertEqual(dry_reply.status, "dry_run")
                self.assertEqual(len(adapter.dry_run_records), 1)
                self.assertEqual(adapter.list_pending_approvals(), [])
                self.assertEqual(alerts, [])
                self.assertEqual(post_requests, [])

            # 即使挂载真实 RuntimeStateRepository，BILI_DRY_RUN=true 也绝不写入 outbound_intents
            memory = MemoryStore(root / "dry_run_memory.db")
            try:
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        _build_mock_bili_http_handler(post_requests=post_requests)
                    )
                ) as http_client:
                    bili_client = BilibiliClient(auth=auth, http_client=http_client)
                    adapter_with_repo = BilibiliAdapter(
                        cfg,
                        _StubBrain(),
                        client=bili_client,
                        auth=auth,
                        runtime_state_repo=memory.runtime_state,
                        send_delay_range=(0.0, 0.0),
                    )
                    adapter_with_repo._pending_public_tokens["bili-msg-dry-repo"] = {
                        "oid": 654321,
                        "root": 11,
                        "parent": 11,
                        "sender_mid": "5002",
                        "cache_key": "video:bili:BV1xx411c7mD",
                    }
                    dry_res2 = await adapter_with_repo.send_thread_reply(
                        public_token="bili-msg-dry-repo",
                        text="演练不写意图日志",
                    )
                    self.assertTrue(dry_res2.ok)
                    self.assertEqual(memory.runtime_state.list_outbound_intents(), [])
            finally:
                memory.close()

    async def test_admin_commands_list_approve_once_reject_and_permission_guard(self) -> None:
        post_requests: list[dict[str, str]] = []
        replies: list[str] = []

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "OWNER_QQ=100001",
                        "ADMIN_USERS=100001",
                        "COMMAND_PREFIX=",
                        "ENABLE_BILIBILI_ADAPTER=true",
                        "BILI_COMMENT_MODE=reply_and_at",
                        "BILI_DRY_RUN=false",
                        "BILI_OWNER_UID=900001",
                        "BILI_ALLOWED_VIDEO_OIDS=BV1xx411c7mD,654321",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="888999")
            )
            limiter = SlidingWindowRateLimiter(
                RateLimitConfig(
                    min_global_interval_seconds=0,
                    max_per_hour=5,
                    max_per_day=15,
                    per_user_cooldown_seconds=0,
                    per_user_max_per_day=5,
                    per_target_max_per_day=5,
                    per_thread_max_total=3,
                )
            )
            memory = MemoryStore(root / "memory.db")
            try:
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        _build_mock_bili_http_handler(post_requests=post_requests)
                    )
                ) as http_client:
                    bili_client = BilibiliClient(auth=auth, http_client=http_client)
                    adapter = BilibiliAdapter(
                        cfg,
                        _StubBrain(),
                        client=bili_client,
                        auth=auth,
                        runtime_state_repo=memory.runtime_state,
                        rate_limiter=limiter,
                        send_delay_range=(0.0, 0.0),
                    )
                    cmd_handler = _build_command_handler(
                        cfg=cfg,
                        memory=memory,
                        bili_adapter=adapter,
                        replies=replies,
                    )

                    adapter._pending_public_tokens["tok-1"] = {
                        "oid": 654321,
                        "root": 401,
                        "parent": 401,
                        "sender_mid": "77701",
                        "cache_key": "video:bili:BV1xx411c7mD",
                    }
                    adapter._pending_public_tokens["tok-2"] = {
                        "oid": 654321,
                        "root": 402,
                        "parent": 402,
                        "sender_mid": "77702",
                        "cache_key": "video:bili:BV1xx411c7mD",
                    }
                    await adapter.send_thread_reply(public_token="tok-1", text="第一条待审回复")
                    await adapter.send_thread_reply(public_token="tok-2", text="第二条待审回复")
                    pending = adapter.list_pending_approvals()
                    self.assertEqual(len(pending), 2)
                    id1, id2 = pending[0].approval_id, pending[1].approval_id

                    # 公开渠道一律跳过斜杠指令
                    public_ctx = CommandContext(
                        session_id="bilibili:thread:tok-1",
                        target_id="tok-1",
                        user_id="qq:user:100001",
                        self_id="bilibili:user:888999",
                        message_id="m0",
                        nickname="主公",
                        text=f"/b站 通过 {id1}",
                        at_user_ids=[],
                        is_private=False,
                        is_at_bot=True,
                        is_public_channel=True,
                    )
                    self.assertFalse(await cmd_handler.handle(public_ctx))
                    self.assertEqual(len(post_requests), 0)

                    # 非管理员调用三个审批指令均被拒绝
                    for raw_cmd in ("/b站 待审", f"/b站 通过 {id1}", f"/b站 拒绝 {id2}"):
                        replies.clear()
                        non_admin_ctx = CommandContext(
                            session_id="qq:dm:200002",
                            target_id="200002",
                            user_id="qq:user:200002",
                            self_id="qq:user:999999",
                            message_id="m1",
                            nickname="普通群友",
                            text=raw_cmd,
                            at_user_ids=[],
                            is_private=True,
                        )
                        self.assertTrue(await cmd_handler.handle(non_admin_ctx))
                        self.assertIn("只有管理员才能用", replies[-1])
                    self.assertEqual(len(post_requests), 0)

                    # 主人查看待审队列
                    def _owner_ctx(command_text: str) -> CommandContext:
                        return CommandContext(
                            session_id="qq:dm:100001",
                            target_id="100001",
                            user_id="qq:user:100001",
                            self_id="qq:user:999999",
                            message_id="m_owner",
                            nickname="主公",
                            text=command_text,
                            at_user_ids=[],
                            is_private=True,
                        )

                    replies.clear()
                    self.assertTrue(await cmd_handler.handle(_owner_ctx("/b站 待审")))
                    self.assertIn(id1, replies[-1])
                    self.assertIn(id2, replies[-1])
                    self.assertIn("第一条待审回复", replies[-1])

                    # /b站 通过 <ID1>：恰好调用 post_comment 1 次，并登记线程与限流计数
                    replies.clear()
                    self.assertTrue(await cmd_handler.handle(_owner_ctx(f"/b站 通过 {id1}")))
                    self.assertEqual(len(post_requests), 1)
                    self.assertEqual(post_requests[0]["oid"], "654321")
                    self.assertEqual(post_requests[0]["root"], "401")
                    self.assertEqual(post_requests[0]["message"], "第一条待审回复")
                    self.assertEqual(limiter.quota_summary()["remaining_hour"], 4)
                    self.assertIn("成功发布", replies[-1])
                    self.assertEqual(len(adapter.thread_store.snapshot()["threads"]), 1)

                    # 同一 ID 再次 /B站 通过：必须拒绝重放，post_comment 调用次数仍为 1
                    replies.clear()
                    self.assertTrue(
                        await cmd_handler.handle(_owner_ctx(f"/B站 通过 {id1.lower()}"))
                    )
                    self.assertEqual(len(post_requests), 1)
                    self.assertIn("不能重复发送", replies[-1])

                    # /b站 拒绝 <ID2>：丢弃且不发评，随后尝试通过亦被拒绝
                    replies.clear()
                    self.assertTrue(await cmd_handler.handle(_owner_ctx(f"/b站 拒绝 {id2}")))
                    self.assertEqual(len(post_requests), 1)
                    self.assertIn("已拒绝并丢弃", replies[-1])

                    replies.clear()
                    self.assertTrue(await cmd_handler.handle(_owner_ctx(f"/b站 通过 {id2}")))
                    self.assertEqual(len(post_requests), 1)
                    self.assertIn("不能重复发送", replies[-1])
                    self.assertEqual(adapter.list_pending_approvals(), [])
            finally:
                memory.close()

    async def test_approval_rechecks_circuit_breaker_and_rate_limiter_under_send_lock(
        self,
    ) -> None:
        post_requests: list[dict[str, str]] = []

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text("BILI_DRY_RUN=false\n", encoding="utf-8")
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="888999")
            )
            memory = MemoryStore(root / "approval_memory.db")
            limiter = SlidingWindowRateLimiter(
                RateLimitConfig(
                    min_global_interval_seconds=0,
                    max_per_hour=1,
                    max_per_day=5,
                    per_user_cooldown_seconds=0,
                    per_user_max_per_day=5,
                    per_target_max_per_day=5,
                    per_thread_max_total=5,
                )
            )
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    _build_mock_bili_http_handler(post_requests=post_requests)
                )
            ) as http_client:
                bili_client = BilibiliClient(auth=auth, http_client=http_client)
                adapter = BilibiliAdapter(
                    cfg,
                    _StubBrain(),
                    client=bili_client,
                    auth=auth,
                    runtime_state_repo=memory.runtime_state,
                    rate_limiter=limiter,
                    send_delay_range=(0.0, 0.0),
                )
                adapter._pending_public_tokens["tok-a"] = {
                    "oid": 654321,
                    "root": 501,
                    "parent": 501,
                    "sender_mid": "601",
                }
                adapter._pending_public_tokens["tok-b"] = {
                    "oid": 654321,
                    "root": 502,
                    "parent": 502,
                    "sender_mid": "602",
                }
                await adapter.send_thread_reply(public_token="tok-a", text="待审A")
                await adapter.send_thread_reply(public_token="tok-b", text="待审B")
                id_a, id_b = [item.approval_id for item in adapter.list_pending_approvals()]

                # 审批前手动熔断：不调用 post_comment，条目保持 pending
                adapter.trip_breaker("manual_test_trip")
                blocked_cb = await adapter.approve_pending_comment(id_a)
                self.assertFalse(blocked_cb.ok)
                self.assertEqual(blocked_cb.status, "breaker_open")
                self.assertEqual(blocked_cb.item_status, "pending")
                self.assertEqual(len(post_requests), 0)

                # 解除熔断后审批 id_a 成功并消耗唯一小时配额
                adapter.reset_breaker()
                sent_a = await adapter.approve_pending_comment(id_a)
                self.assertTrue(sent_a.ok)
                self.assertEqual(sent_a.status, "sent")
                self.assertEqual(len(post_requests), 1)

                # 紧接着审批 id_b 被限流拦截：不调用 post_comment，条目保持 pending
                blocked_rl = await adapter.approve_pending_comment(id_b)
                self.assertFalse(blocked_rl.ok)
                self.assertEqual(blocked_rl.status, "rate_limited")
                self.assertEqual(blocked_rl.item_status, "pending")
                self.assertEqual(len(post_requests), 1)
                self.assertEqual(
                    [item.approval_id for item in adapter.list_pending_approvals()],
                    [id_b],
                )

            memory.close()

    async def test_expiration_and_adapter_restart_recovery(self) -> None:
        post_requests: list[dict[str, str]] = []
        now = 1_750_000_000

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "BILI_DRY_RUN=false\nBILI_APPROVAL_TTL_SECONDS=600\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="888999")
            )
            memory = MemoryStore(root / "recovery_memory.db")
            queue_path = root / "runtime" / "bili_approval_queue.json"
            store1 = BiliApprovalStore(queue_path, clock=lambda: float(now))
            expired_item = store1.enqueue(
                kind="reply",
                oid=654321,
                root=901,
                parent=901,
                sender_mid="111",
                text="即将过期的草稿",
                cache_key="video:bili:BV1xx411c7mD",
                ttl_seconds=600,
                now_ts=now,
            )
            active_item = store1.enqueue(
                kind="reply",
                oid=654321,
                root=902,
                parent=902,
                sender_mid="222",
                text="重启后仍有效的草稿",
                cache_key="video:bili:BV1xx411c7mD",
                ttl_seconds=600,
                now_ts=now + 400,
            )
            assert expired_item is not None and active_item is not None

            # 时间推进到 now + 700，重新构造 BiliApprovalStore 与 BilibiliAdapter 模拟重启
            now += 700
            store_restarted = BiliApprovalStore(queue_path, clock=lambda: float(now))
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    _build_mock_bili_http_handler(post_requests=post_requests)
                )
            ) as http_client:
                bili_client = BilibiliClient(auth=auth, http_client=http_client)
                adapter_restarted = BilibiliAdapter(
                    cfg,
                    _StubBrain(),
                    client=bili_client,
                    auth=auth,
                    approval_store=store_restarted,
                    runtime_state_repo=memory.runtime_state,
                    wall_clock=lambda: float(now),
                    send_delay_range=(0.0, 0.0),
                )

                pending_after_restart = adapter_restarted.list_pending_approvals(now_ts=now)
                self.assertEqual(
                    [item.approval_id for item in pending_after_restart],
                    [active_item.approval_id],
                )
                expired_reloaded = store_restarted.get(expired_item.approval_id, now_ts=now)
                assert expired_reloaded is not None
                self.assertEqual(expired_reloaded.status, "expired")

                persisted_json = json.loads(queue_path.read_text(encoding="utf-8"))
                statuses_by_id = {
                    entry["approval_id"]: entry["status"] for entry in persisted_json["items"]
                }
                self.assertEqual(statuses_by_id[expired_item.approval_id], "expired")
                self.assertEqual(statuses_by_id[active_item.approval_id], "pending")

                # 过期条目无法通过审批
                exp_res = await adapter_restarted.approve_pending_comment(
                    expired_item.approval_id,
                    now_ts=now,
                )
                self.assertFalse(exp_res.ok)
                self.assertEqual(exp_res.status, "expired")
                self.assertEqual(len(post_requests), 0)

                # 未过期条目在重启后的新适配器上可正常通过并发评
                ok_res = await adapter_restarted.approve_pending_comment(
                    active_item.approval_id,
                    now_ts=now,
                )
                self.assertTrue(ok_res.ok)
                self.assertEqual(ok_res.status, "sent")
                self.assertEqual(len(post_requests), 1)
                self.assertEqual(post_requests[0]["root"], "902")
                self.assertEqual(post_requests[0]["message"], "重启后仍有效的草稿")

            memory.close()

    async def test_pending_queue_capacity_limit_20_rejects_21st_draft(self) -> None:
        self.assertEqual(MAX_PENDING_APPROVALS, 20)
        post_requests: list[dict[str, str]] = []

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text("BILI_DRY_RUN=false\n", encoding="utf-8")
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            memory = MemoryStore(root / "capacity_memory.db")
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="888999")
            )
            limiter = SlidingWindowRateLimiter(
                RateLimitConfig(
                    min_global_interval_seconds=0,
                    max_per_hour=100,
                    max_per_day=100,
                    per_user_cooldown_seconds=0,
                    per_user_max_per_day=100,
                    per_target_max_per_day=100,
                    per_thread_max_total=100,
                )
            )
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    _build_mock_bili_http_handler(post_requests=post_requests)
                )
            ) as http_client:
                bili_client = BilibiliClient(auth=auth, http_client=http_client)
                adapter = BilibiliAdapter(
                    cfg,
                    _StubBrain(),
                    client=bili_client,
                    auth=auth,
                    runtime_state_repo=memory.runtime_state,
                    rate_limiter=limiter,
                    send_delay_range=(0.0, 0.0),
                )

                for idx in range(MAX_PENDING_APPROVALS):
                    tok = f"tok-cap-{idx}"
                    adapter._pending_public_tokens[tok] = {
                        "oid": 654321,
                        "root": 1000 + idx,
                        "parent": 1000 + idx,
                        "sender_mid": f"user_{idx}",
                    }
                    res = await adapter.send_thread_reply(
                        public_token=tok,
                        text=f"待审草稿 #{idx}",
                    )
                    self.assertEqual(res.status, "pending_approval")

                self.assertEqual(len(adapter.list_pending_approvals()), 20)

                # 第 21 条草稿因待审已满被拒绝入队
                adapter._pending_public_tokens["tok-cap-overflow"] = {
                    "oid": 654321,
                    "root": 2099,
                    "parent": 2099,
                    "sender_mid": "user_overflow",
                }
                overflow_res = await adapter.send_thread_reply(
                    public_token="tok-cap-overflow",
                    text="第21条溢出草稿",
                )
                self.assertFalse(overflow_res.ok)
                self.assertEqual(overflow_res.status, "rejected")
                self.assertEqual(len(adapter.list_pending_approvals()), 20)
                self.assertEqual(len(post_requests), 0)

            memory.close()

    async def test_legacy_approval_queue_without_public_token_restores_and_approves_cleanly(
        self,
    ) -> None:
        post_requests: list[dict[str, str]] = []
        now = 1_760_000_000

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text("BILI_DRY_RUN=false\n", encoding="utf-8")
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            memory = MemoryStore(root / "legacy_memory.db")
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="888999")
            )

            queue_path = root / "runtime" / "bili_approval_queue.json"
            queue_path.parent.mkdir(parents=True, exist_ok=True)
            legacy_payload = {
                "schema_version": 1,
                "items": [
                    {
                        "approval_id": "LEG001",
                        "kind": "reply",
                        "oid": 654321,
                        "root": 8801,
                        "parent": 8801,
                        "sender_mid": "33301",
                        "text": "旧版无 public_token 字段的待审回复",
                        "cache_key": "video:bili:BV1xx411c7mD",
                        "target_hint": "视频 BV1xx411c7mD 评论区",
                        "created_at": now,
                        "expires_at": now + 3600,
                        "status": "pending",
                        "updated_at": now,
                        "sent_rpid": 0,
                        "failure_reason": "",
                    },
                    {
                        "approval_id": "LEG002",
                        "kind": "main_comment",
                        "oid": 654321,
                        "root": 0,
                        "parent": 0,
                        "sender_mid": "900001",
                        "text": "旧版无 public_token 字段的主评论",
                        "cache_key": "video:bili:BV1xx411c7mD",
                        "target_hint": "《测试》(BV1xx411c7mD)",
                        "created_at": now + 1,
                        "expires_at": now + 3600,
                        "status": "pending",
                        "updated_at": now + 1,
                        "sent_rpid": 0,
                        "failure_reason": "",
                    },
                ],
            }
            queue_path.write_text(
                json.dumps(legacy_payload, ensure_ascii=False),
                encoding="utf-8",
            )

            legacy_store = BiliApprovalStore(queue_path, clock=lambda: float(now + 10))
            self.assertFalse(legacy_store.safe_mode)
            restored_pending = legacy_store.list_pending(now_ts=now + 10)
            self.assertEqual([it.approval_id for it in restored_pending], ["LEG001", "LEG002"])
            self.assertEqual(restored_pending[0].public_token, "")
            self.assertEqual(restored_pending[1].public_token, "")

            limiter = SlidingWindowRateLimiter(
                RateLimitConfig(
                    min_global_interval_seconds=0,
                    max_per_hour=10,
                    max_per_day=15,
                    per_user_cooldown_seconds=0,
                    per_user_max_per_day=5,
                    per_target_max_per_day=5,
                    per_thread_max_total=5,
                )
            )
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    _build_mock_bili_http_handler(post_requests=post_requests)
                )
            ) as http_client:
                bili_client = BilibiliClient(auth=auth, http_client=http_client)
                adapter = BilibiliAdapter(
                    cfg,
                    _StubBrain(),
                    client=bili_client,
                    auth=auth,
                    approval_store=legacy_store,
                    runtime_state_repo=memory.runtime_state,
                    wall_clock=lambda: float(now + 10),
                    rate_limiter=limiter,
                    send_delay_range=(0.0, 0.0),
                )
                r1 = await adapter.approve_pending_comment("LEG001", now_ts=now + 20)
                r2 = await adapter.approve_pending_comment("LEG002", now_ts=now + 100)
                self.assertTrue(r1.ok)
                self.assertTrue(r2.ok)
                self.assertEqual(len(post_requests), 2)
                threads = adapter.thread_store.snapshot()["threads"]
                self.assertEqual(len(threads), 2)
                for th in threads:
                    self.assertTrue(str(th["public_token"]).startswith("bili-thread-"))
                    self.assertNotIn("654321", str(th["public_token"]))

            memory.close()

    def test_layer_isolation_and_no_bilibili_fields_in_core_sqlite(self) -> None:
        approval_store_path = CHATROBOT_ROOT / "src" / "adapters" / "bilibili" / "approval_store.py"
        tree = ast.parse(
            approval_store_path.read_text(encoding="utf-8"),
            filename=str(approval_store_path),
        )
        imported_modules: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.append(node.module)

        for mod in imported_modules:
            self.assertFalse(
                mod == "core" or mod.startswith("core."),
                f"approval_store.py 不得导入 core 模块: {mod}",
            )

        forbidden_bili_columns = {"oid", "rpid", "root_rpid", "parent_rpid", "aid", "cid"}
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory.db")
            try:
                with store.db.lock:
                    tables = [
                        row[0]
                        for row in store.db.conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    ]
                    for table in tables:
                        cols = {
                            row[1]
                            for row in store.db.conn.execute(
                                f"PRAGMA table_info({table})"
                            ).fetchall()
                        }
                        self.assertTrue(
                            cols.isdisjoint(forbidden_bili_columns),
                            f"核心表 {table} 混入了 B 站专属列: {cols & forbidden_bili_columns}",
                        )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
