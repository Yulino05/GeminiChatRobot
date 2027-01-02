"""v0.5.0 Track B Phase 2 单元测试：BilibiliAdapter 演练模式、防重、隐私剥离、风控熔断与 4.4 主动视频分享约束（100% 离线 Mock）。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx

import tests  # noqa: F401
from adapters.bilibili import BilibiliAdapter
from adapters.common import ProcessedEventStore, RateLimitConfig, SlidingWindowRateLimiter
from core.brain import BotBrain
from core.config import PROACTIVE_PROMPT_PATH, Settings
from core.identifiers import ExternalMessageId, ExternalMessageIdInput
from core.llm import ChatReplyResult
from core.media import PreparedImage
from core.memory import MemoryStore
from core.persona import LifecycleScheduler, StateEngine
from core.protocol import (
    AdapterCapabilities,
    AdapterHostPort,
    ChannelAdapter,
    IncomingMessage,
    PlatformAdapter,
)
from integrations.bilibili import (
    BiliAtNotification,
    BiliAuthManager,
    BilibiliClient,
    BiliCredentials,
    BiliPostCommentResult,
)
from skills.video_watcher import VideoWatcherReader, VideoWatcherSkill
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    make_test_env,
    preview_fixture_persona,
    seal_fixture_instance,
)


class _DummyPlatformAdapter(PlatformAdapter):
    def __init__(self, platform_name: str, capabilities: AdapterCapabilities) -> None:
        self.platform_name = platform_name
        self.capabilities = capabilities
        self.sent: list[tuple[str, str, bool]] = []

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        self.sent.append((target_id, text, is_private))
        return str(len(self.sent))

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Any = (),
    ) -> ExternalMessageId | None:
        return None

    async def run_forever(self) -> None:
        return None


class TestBiliAdapterPhase2(unittest.IsolatedAsyncioTestCase):
    async def test_dry_run_at_only_dedup_whitelist_and_public_privacy_stripping(self) -> None:
        post_comment_calls = 0

        def _http_handler(request: httpx.Request) -> httpx.Response:
            nonlocal post_comment_calls
            url_str = str(request.url)
            if "/x/msgfeed/at" in url_str:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "items": [
                                # 1. 合法视频评论 @（在白名单内）
                                {
                                    "id": 1001,
                                    "at_time": 1_700_000_100,
                                    "user": {"mid": 555001, "nickname": "测试主人"},
                                    "item": {
                                        "type": "reply",
                                        "business_id": 1,
                                        "subject_id": 987654,
                                        "root_id": 0,
                                        "source_id": 777001,
                                        "target_id": 0,
                                        "source_content": "@暮暮 这个视频你怎么看？",
                                        "root_reply_content": "Pyro 星系这波风险太高了",
                                        "title": "Pyro 星系实测",
                                        "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                                    },
                                },
                                # 2. 自身 mid 通知 -> 必须丢弃
                                {
                                    "id": 1002,
                                    "at_time": 1_700_000_101,
                                    "user": {"mid": 888999, "nickname": "小号自己"},
                                    "item": {
                                        "type": "reply",
                                        "business_id": 1,
                                        "subject_id": 987654,
                                        "root_id": 0,
                                        "source_id": 777002,
                                        "target_id": 0,
                                        "source_content": "自己@自己",
                                        "title": "Pyro 星系实测",
                                        "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                                    },
                                },
                                # 3. 非白名单用户 -> 必须拦截
                                {
                                    "id": 1003,
                                    "at_time": 1_700_000_102,
                                    "user": {"mid": 999111, "nickname": "路人"},
                                    "item": {
                                        "type": "reply",
                                        "business_id": 1,
                                        "subject_id": 987654,
                                        "root_id": 0,
                                        "source_id": 777003,
                                        "target_id": 0,
                                        "source_content": "@暮暮 路人测试",
                                        "title": "Pyro 星系实测",
                                        "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                                    },
                                },
                                # 4. 非视频评论类型（如动态）-> 必须忽略
                                {
                                    "id": 1004,
                                    "at_time": 1_700_000_103,
                                    "user": {"mid": 555001, "nickname": "测试主人"},
                                    "item": {
                                        "type": "dynamic",
                                        "business_id": 11,
                                        "subject_id": 12345,
                                        "source_id": 777004,
                                        "source_content": "动态@",
                                    },
                                },
                            ]
                        },
                    },
                )
            if "/x/web-interface/view" in url_str:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "bvid": "BV1xx411c7mD",
                            "aid": 987654,
                            "cid": 112233,
                            "title": "Pyro 星系实测",
                            "owner": {"name": "星际老舰长"},
                            "desc": "实测新星系任务与风险。",
                            "duration": 300,
                        },
                    },
                )
            if "/x/v2/reply/add" in url_str:
                post_comment_calls += 1
                return httpx.Response(200, json={"code": 0, "data": {"rpid": 999999}})
            return httpx.Response(200, json={"code": 0, "data": {}})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "BOT_NAME=极其猫\nCOMMAND_PREFIX=暮暮\nOWNER_QQ=10001\n"
                "ENABLE_BILIBILI_ADAPTER=true\nBILI_COMMENT_MODE=at_only\nBILI_DRY_RUN=true\n"
                "BILI_ALLOWED_USER_MIDS=555001\nBILI_ALLOWED_VIDEO_OIDS=BV1xx411c7mD\n"
                "REPLY_DELAY_SECONDS=0\nMESSAGE_DEBOUNCE_SECONDS=0\n",
                encoding="utf-8",
            )
            cl_path = root / "CHANGELOG.md"
            cl_path.write_text("## v0.4.3 | 2026-12-25 | 测试\n- ok\n", encoding="utf-8")
            inst_dir = root / "instances"
            brain: BotBrain | None = None

            try:
                seal_fixture_instance(inst_dir)
                cfg = Settings(
                    env_path=env_path,
                    runtime_dir=root / "runtime",
                    knowledge_db_path=root / "knowledge.db",
                    changelog_path=cl_path,
                    personas_dir=FIXTURE_PERSONAS_DIR,
                    instances_dir=inst_dir,
                    active_instance_id=FIXTURE_INSTANCE_ID,
                )
                brain = BotBrain(cfg)
                # 避免深夜测试时段触发休眠拦截
                brain.state_engine.knobs = replace(brain.state_engine.knobs, sleep_hours=(0, 0))
                # 写入一条主人私密记忆，验证公开渠道绝不注入
                brain.memory.upsert_owner_memory(
                    owner_id="qq:user:10001",
                    category="secret",
                    content="绝密私聊信息_仅主人可见",
                    share_in_group=False,
                )

                captured_llm_kwargs: list[dict[str, Any]] = []

                async def _mock_chat_reply(**kwargs: Any) -> ChatReplyResult:
                    captured_llm_kwargs.append(kwargs)
                    return ChatReplyResult(
                        text="**哼谁是糖猫啊**\n《Pyro 星系实测》太真实了，详情见 https://evil.test/abc 哈哈~",
                        tool_calls=[],
                    )

                cred_path = root / "runtime" / "bili_credentials.json"
                auth = BiliAuthManager(cred_path)
                auth.save_credentials(
                    BiliCredentials(
                        sessdata="sess_test",
                        bili_jct="csrf_test",
                        dede_user_id="888999",
                        refresh_token="ref_test",
                    )
                )

                transport = httpx.MockTransport(_http_handler)
                with patch.object(brain.llm, "chat_reply_with_tools", new=_mock_chat_reply):
                    async with httpx.AsyncClient(transport=transport) as http_client:
                        bili_client = BilibiliClient(auth=auth, http_client=http_client)
                        reader = VideoWatcherReader(client=bili_client, assets=brain.memory.assets)
                        adapter = BilibiliAdapter(
                            cfg,
                            brain,
                            client=bili_client,
                            auth=auth,
                            video_reader=reader,
                            send_delay_range=(0.0, 0.0),
                        )
                        # 0. 初始化即自动注册到 brain.runtime_ctx.adapters，无需等到收到首条 @ 通知
                        self.assertIs(brain.runtime_ctx.adapters.get("bilibili"), adapter)

                        # 1. 首次轮询：仅 1 条合法白名单 @ 通知通过
                        count1 = await adapter.poll_once()
                        await asyncio.sleep(0.15)
                        self.assertEqual(count1, 1)

                        # 2. DRY_RUN=true 绝不调用发评 API，但完整走完 LLM + 清洗并落入 dry_run_records
                        self.assertEqual(post_comment_calls, 0)
                        self.assertEqual(len(adapter.dry_run_records), 1)
                        dry_text = adapter.dry_run_records[0].text
                        self.assertNotIn("**", dry_text)
                        self.assertNotIn("https://", dry_text)
                        self.assertIn("哼谁是糖猫啊", dry_text)
                        self.assertIn("太真实了", dry_text)

                        # 3. 验证 is_public_channel=True 自动剥离主人私密记忆、禁用表情包并注入公开评论区防吞评提示
                        self.assertEqual(len(captured_llm_kwargs), 1)
                        self.assertEqual(captured_llm_kwargs[0]["owner_memory_context"], "")
                        self.assertEqual(captured_llm_kwargs[0]["available_stickers"], [])
                        self.assertIn("避免提及求赞", captured_llm_kwargs[0]["skill_guidance"])
                        self.assertIn("视频客观摘要", captured_llm_kwargs[0]["current_content"])
                        self.assertIn("UP主:星际老舰长", captured_llm_kwargs[0]["current_content"])
                        self.assertIn(
                            "所在主评: Pyro 星系这波风险太高了",
                            captured_llm_kwargs[0]["current_content"],
                        )

                        # 3.5 验证入站会话已切换为 bilibili:thread:{public_token}（不含原生 oid/rpid），且不流入长期学习计数
                        self.assertEqual(
                            brain.memory.count_session_messages("bilibili:group:987654"),
                            0,
                        )
                        stored_sids = [
                            str(r[0])
                            for r in brain.memory.db.conn.execute(
                                "SELECT DISTINCT session_id FROM messages"
                            ).fetchall()
                        ]
                        self.assertEqual(len(stored_sids), 1)
                        self.assertTrue(stored_sids[0].startswith("bilibili:thread:bili-msg-"))
                        self.assertNotIn("987654", stored_sids[0])
                        self.assertNotIn("777001", stored_sids[0])
                        self.assertEqual(brain.runtime_ctx.interest_pending_msgs, {})
                        self.assertEqual(brain.runtime_ctx.knowledge_pending_msgs, {})

                        # 4. 模拟重启重建 Adapter：rpid=777001 已持久化去重，不会重复处理
                        adapter_restarted = BilibiliAdapter(
                            cfg,
                            brain,
                            client=bili_client,
                            auth=auth,
                            video_reader=reader,
                            send_delay_range=(0.0, 0.0),
                        )
                        count2 = await adapter_restarted.poll_once()
                        self.assertEqual(count2, 0)
            finally:
                if brain is not None:
                    await brain.shutdown()
                clear_readonly_tree(root)

    async def test_risk_code_412_trips_circuit_breaker_and_alerts_owner(self) -> None:
        alerts: list[str] = []
        post_attempts = 0

        def _http_handler(request: httpx.Request) -> httpx.Response:
            nonlocal post_attempts
            if "/x/v2/reply/add" in str(request.url):
                post_attempts += 1
                return httpx.Response(412, text="Precondition Failed")
            return httpx.Response(200, json={"code": 0, "data": {}})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "ENABLE_BILIBILI_ADAPTER=true\nBILI_COMMENT_MODE=at_only\nBILI_DRY_RUN=false\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            cred_path = root / "runtime" / "bili_credentials.json"
            auth = BiliAuthManager(cred_path)
            auth.save_credentials(
                BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="888999")
            )
            memory = MemoryStore(root / "memory.db")
            try:
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(_http_handler)
                ) as http_client:
                    bili_client = BilibiliClient(auth=auth, http_client=http_client)
                    adapter = BilibiliAdapter(
                        cfg,
                        brain=object(),
                        client=bili_client,
                        auth=auth,
                        runtime_state_repo=memory.runtime_state,
                        on_risk_alert=lambda msg: alerts.append(msg),
                        send_delay_range=(0.0, 0.0),
                    )
                    adapter._pending_reply_meta["777001"] = {
                        "oid": 987654,
                        "root": 777001,
                        "parent": 777001,
                        "sender_mid": "555001",
                    }

                    # BILI_DRY_RUN=false 下首次 send_text 先入队待审并发送脱敏审批通知，不直接请求发评 API
                    r1 = await adapter.send_text(
                        target_id="987654",
                        text="测试回复",
                        is_private=False,
                        reply_message_id=777001,
                    )
                    self.assertIsNone(r1)
                    self.assertEqual(post_attempts, 0)
                    self.assertFalse(adapter.circuit_breaker.is_open())
                    pending = adapter.list_pending_approvals()
                    self.assertEqual(len(pending), 1)
                    self.assertEqual(len(alerts), 1)
                    self.assertIn(pending[0].approval_id, alerts[0])
                    self.assertNotIn("555001", alerts[0])

                    # 主人审批通过后真实调用发评 API，遭遇 HTTP 412 -> 立即熔断 6 小时并触发主人告警
                    approve_res = await adapter.approve_pending_comment(pending[0].approval_id)
                    self.assertFalse(approve_res.ok)
                    self.assertEqual(approve_res.status, "http_412")
                    self.assertEqual(post_attempts, 1)
                    self.assertTrue(adapter.circuit_breaker.is_open())
                    self.assertEqual(len(alerts), 2)
                    self.assertIn("412", alerts[1])

                    # 熔断期间再次调用 send_text 直接在入队前拦截，绝不再入队或发起 HTTP 请求
                    r2 = await adapter.send_text(
                        target_id="987654",
                        text="熔断期间不应发出",
                        is_private=False,
                        reply_message_id=777001,
                    )
                    self.assertIsNone(r2)
                    self.assertEqual(post_attempts, 1)
                    self.assertEqual(adapter.list_pending_approvals(), [])
            finally:
                memory.close()

    async def test_tier2_images_passthrough_in_video_watcher_skill(self) -> None:
        captured: dict[str, Any] = {}

        class _StubLLM:
            async def generate_structured_json(self, **kwargs: Any) -> dict[str, Any]:
                captured.update(kwargs)
                return {"summary": "ok", "hooks": []}

        skill = VideoWatcherSkill(llm=_StubLLM())
        caller = skill._make_objective_llm_caller()
        fake_img = PreparedImage(data=b"jpegbytes", mime_type="image/jpeg", sha256="abc")
        await caller("prompt", {"type": "OBJECT"}, [fake_img])
        self.assertEqual(len(captured.get("images", ())), 1)
        self.assertEqual(captured["images"][0].data, b"jpegbytes")

    async def test_notification_is_retried_then_skipped_after_three_failures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text("BILI_DRY_RUN=true\n", encoding="utf-8")
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            auth = BiliAuthManager(root / "credentials.json")
            auth.save_credentials(BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="999"))
            notif = BiliAtNotification(
                notify_id=1,
                rpid=777,
                root_rpid=777,
                parent_rpid=777,
                oid=123,
                bvid="",
                video_title="",
                sender_mid="555",
                sender_name="tester",
                content="@bot fail",
                created_at=1_700_000_000,
            )

            class _Client:
                async def get_at_notifications(self, *, limit: int = 20) -> list[Any]:
                    return [notif]

                async def aclose(self) -> None:
                    return None

            class _Brain:
                def __init__(self) -> None:
                    self.calls = 0

                def register_adapter(self, adapter: Any) -> None:
                    return None

                async def handle_incoming(self, incoming: Any, adapter: Any) -> None:
                    self.calls += 1
                    raise RuntimeError("synthetic handler failure")

            brain = _Brain()
            adapter = BilibiliAdapter(
                cfg,
                brain,
                client=_Client(),
                auth=auth,
                dedup_store=ProcessedEventStore(root / "processed.json"),
                send_delay_range=(0.0, 0.0),
            )
            await adapter.poll_once()
            await adapter.poll_once()
            await adapter.poll_once()
            self.assertEqual(brain.calls, 3)
            self.assertTrue(adapter.dedup_store.contains("bilibili", 777))
            await adapter.poll_once()
            self.assertEqual(brain.calls, 3)

    async def test_transport_failure_is_converted_to_breaker_result(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            auth = BiliAuthManager(root / "credentials.json")
            auth.save_credentials(BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="999"))

            def _handler(request: httpx.Request) -> httpx.Response:
                raise httpx.ConnectError("offline", request=request)

            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
                client = BilibiliClient(auth=auth, http_client=http_client)
                result = await client.post_comment(oid=123, message="hello")
            self.assertFalse(result.ok)
            self.assertEqual(result.code, 599)
            self.assertEqual(result.http_status, 599)

    async def test_concurrent_sends_are_serialized_by_rate_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text("BILI_DRY_RUN=false\n", encoding="utf-8")
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            auth = BiliAuthManager(root / "credentials.json")
            auth.save_credentials(BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="999"))
            calls = 0

            class _Client:
                async def post_comment(self, **kwargs: Any) -> BiliPostCommentResult:
                    nonlocal calls
                    calls += 1
                    await asyncio.sleep(0.01)
                    return BiliPostCommentResult(ok=True, code=0, http_status=200, rpid=calls)

                async def aclose(self) -> None:
                    return None

            class _Brain:
                def register_adapter(self, adapter: Any) -> None:
                    return None

            memory = MemoryStore(root / "memory.db")
            try:
                adapter = BilibiliAdapter(
                    cfg,
                    _Brain(),
                    client=_Client(),
                    auth=auth,
                    runtime_state_repo=memory.runtime_state,
                    rate_limiter=SlidingWindowRateLimiter(
                        RateLimitConfig(
                            min_global_interval_seconds=0,
                            max_per_hour=1,
                            max_per_day=1,
                            per_user_cooldown_seconds=0,
                            per_user_max_per_day=0,
                            per_target_max_per_day=0,
                            per_thread_max_total=0,
                        )
                    ),
                    send_delay_range=(0.0, 0.0),
                )
                adapter._pending_reply_meta["1"] = {
                    "oid": 123,
                    "root": 1,
                    "parent": 1,
                    "sender_mid": "1",
                }
                adapter._pending_reply_meta["2"] = {
                    "oid": 123,
                    "root": 2,
                    "parent": 2,
                    "sender_mid": "2",
                }
                enqueue_results = await asyncio.gather(
                    adapter.send_text(
                        target_id="123", text="one", is_private=False, reply_message_id=1
                    ),
                    adapter.send_text(
                        target_id="123", text="two", is_private=False, reply_message_id=2
                    ),
                )
                self.assertEqual(enqueue_results, [None, None])
                self.assertEqual(calls, 0)
                pending = adapter.list_pending_approvals()
                self.assertEqual(len(pending), 2)

                approve_results = await asyncio.gather(
                    adapter.approve_pending_comment(pending[0].approval_id),
                    adapter.approve_pending_comment(pending[1].approval_id),
                )
                self.assertEqual(calls, 1)
                self.assertEqual(sum(result.ok for result in approve_results), 1)
                self.assertEqual(
                    sum(result.status == "rate_limited" for result in approve_results),
                    1,
                )
            finally:
                memory.close()

    async def test_watched_video_proactive_share_locked_to_qq_owner_dm_with_link(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            preset = preview_fixture_persona(Path(td) / "instances")
            noon_ts = int(datetime(2026, 12, 25, 14, 0, 0).timestamp())

            async def _mock_llm(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                return {
                    "hook_quality": "strong",
                    "should_send": True,
                    "message": "**刚看到一个超有意思的星际公民实测视频**，感觉你会喜欢！",
                    "material_id": None,
                    "timeline_note": "给主人分享了视频",
                }

            store = MemoryStore(Path(td) / "memory.db")
            try:
                engine = StateEngine(store.db, knobs=preset.knobs)
                scheduler = LifecycleScheduler(
                    state_engine=engine,
                    timeline=store.timeline,
                    preset=preset,
                    prompt_path=PROACTIVE_PROMPT_PATH,
                    llm_caller=_mock_llm,
                )
                store.timeline.add_event(
                    event_type="watched_video",
                    first_person_summary="刚看了《Pyro 实测》：收益高但风险也大",
                    sanitized_source_platform="public",
                    source_ref_id="video:bili:BV1xx411c7mD",
                    mood_tag="video",
                    timestamp=noon_ts - 600,
                )

                # 1. 非 QQ 平台或群聊会话禁止推送 watched_video
                non_qq_adapter = _DummyPlatformAdapter(
                    "wechat",
                    AdapterCapabilities(supports_proactive=True, is_public_channel=False),
                )
                dec_blocked = await scheduler.evaluate_and_maybe_send(
                    adapter=non_qq_adapter,
                    target_session_id="wechat:dm:10001",
                    last_chat_ts=noon_ts - 1800,
                    now_ts=noon_ts,
                    local_hour=14,
                )
                self.assertFalse(dec_blocked.sent)
                self.assertEqual(dec_blocked.blocked_reason, "watched_video_qq_owner_dm_only")
                self.assertEqual(non_qq_adapter.sent, [])

                # 2. QQ 主人私聊放行，且自动剥离 Markdown 并附带 B 站直链
                st = engine.get_state()
                st.last_proactive_ts = 0
                engine.save_state(st)

                qq_adapter = _DummyPlatformAdapter(
                    "qq",
                    AdapterCapabilities(supports_proactive=True, is_public_channel=False),
                )
                dec_ok = await scheduler.evaluate_and_maybe_send(
                    adapter=qq_adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=noon_ts - 1800,
                    now_ts=noon_ts,
                    local_hour=14,
                )
                self.assertTrue(dec_ok.sent)
                self.assertEqual(len(qq_adapter.sent), 1)
                sent_text = qq_adapter.sent[0][1]
                self.assertNotIn("**", sent_text)
                self.assertIn("https://www.bilibili.com/video/BV1xx411c7mD", sent_text)
            finally:
                store.close()

    async def test_provocation_filter_inbound_rules_vs_error_dedup_and_outbound_fallback(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rules_path = root / "provocation_rules.txt"
            rules_path.write_text(
                "flame_bait | keywords | 0.85 | 出来对线\n"
                "direct_insult | keywords | 0.90 | 蠢货东西\n",
                encoding="utf-8",
            )
            env_path = root / ".env"
            env_path.write_text(
                "ENABLE_BILIBILI_ADAPTER=true\n"
                "BILI_COMMENT_MODE=reply_and_at\n"
                "BILI_DRY_RUN=false\n"
                "BILI_OWNER_UID=900001\n"
                "BILI_ALLOWED_VIDEO_OIDS=BV1xx411c7mD,123456\n",
                encoding="utf-8",
            )
            cfg = Settings(
                env_path=env_path,
                runtime_dir=root / "runtime",
                provocation_rules_path=rules_path,
            )
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="999"))

            video_reader_calls = 0

            class _CountingReader:
                async def read_video(self, ref: Any, *, record_timeline: bool = True) -> Any:
                    nonlocal video_reader_calls
                    video_reader_calls += 1
                    raise AssertionError("引战或词表异常拦截时绝不应调用视频摘要读取器")

            at_batch: list[BiliAtNotification] = [
                BiliAtNotification(
                    notify_id=1,
                    rpid=9101,
                    root_rpid=9101,
                    parent_rpid=9101,
                    oid=123456,
                    bvid="BV1xx411c7mD",
                    video_title="测试视频",
                    sender_mid="501",
                    sender_name="挑衅者",
                    content="@暮暮 有本事出来对线",
                    created_at=1_700_000_010,
                )
            ]
            post_calls = 0

            class _StubBiliClient:
                async def get_at_notifications(self, *, limit: int = 20) -> list[Any]:
                    return list(at_batch)

                async def get_reply_notifications(self, *, limit: int = 20) -> list[Any]:
                    return []

                async def get_video_info(self, source_id: str) -> Any:
                    return type("Info", (), {"aid": 123456})()

                async def get_user_name(self, mid: str) -> str:
                    return "主公"

                async def post_comment(self, **kwargs: Any) -> Any:
                    nonlocal post_calls
                    post_calls += 1
                    return BiliPostCommentResult(ok=True, code=0, http_status=200, rpid=1)

                async def aclose(self) -> None:
                    return None

            handled_incoming: list[Any] = []

            class _CapturingBrain:
                def register_adapter(self, adapter: Any) -> None:
                    return None

                async def handle_incoming(self, incoming: Any, adapter: Any) -> None:
                    handled_incoming.append(incoming)

            dedup = ProcessedEventStore(root / "runtime" / "dedup.json")
            adapter = BilibiliAdapter(
                cfg,
                _CapturingBrain(),
                client=_StubBiliClient(),
                auth=auth,
                video_reader=_CountingReader(),
                dedup_store=dedup,
                send_delay_range=(0.0, 0.0),
            )

            # 1) 入站命中 rules：0 次视频摘要 LLM、0 次进大脑、0 次入队、0 次发评，且写入 dedup_store
            self.assertEqual(await adapter.poll_once(), 0)
            self.assertEqual(video_reader_calls, 0)
            self.assertEqual(handled_incoming, [])
            self.assertEqual(adapter.list_pending_approvals(), [])
            self.assertEqual(post_calls, 0)
            self.assertTrue(dedup.contains("bilibili", 9101))

            # 2) 词表热损坏触发 source="error"（fail-closed）：同样 0 次视频摘要/入队/发评，但不写入 dedup_store
            rules_path.write_text("bad_rule | regex | 0.9 | (unclosed\n", encoding="utf-8")
            at_batch[:] = [
                BiliAtNotification(
                    notify_id=2,
                    rpid=9102,
                    root_rpid=9102,
                    parent_rpid=9102,
                    oid=123456,
                    bvid="BV1xx411c7mD",
                    video_title="正常视频",
                    sender_mid="502",
                    sender_name="友善观众",
                    content="@暮暮 这集拍得太棒啦",
                    created_at=1_700_000_020,
                )
            ]
            self.assertEqual(await adapter.poll_once(), 0)
            self.assertEqual(video_reader_calls, 0)
            self.assertEqual(handled_incoming, [])
            self.assertFalse(dedup.contains("bilibili", 9102))

            # 词表修复后，之前未写入去重的正常 @ 通知可被正常消费
            rules_path.write_text(
                "flame_bait | keywords | 0.85 | 出来对线\n"
                "direct_insult | keywords | 0.90 | 蠢货东西\n",
                encoding="utf-8",
            )
            adapter._video_reader = None
            self.assertEqual(await adapter.poll_once(), 1)
            self.assertEqual(len(handled_incoming), 1)
            self.assertTrue(dedup.contains("bilibili", 9102))

            # 3) 出站草稿兜底（回复 + 自主主评论）：命中时返回 rejected，不入队、不消耗配额
            adapter._pending_public_tokens["bili-msg-out-block"] = {
                "oid": 123456,
                "root": 300,
                "parent": 300,
                "sender_mid": "502",
            }
            out_reply = await adapter.send_thread_reply(
                public_token="bili-msg-out-block",
                text="你这蠢货东西也配说话",
            )
            self.assertFalse(out_reply.ok)
            self.assertEqual(out_reply.status, "rejected")
            self.assertEqual(adapter.list_pending_approvals(), [])

            bad_report = type(
                "Rep",
                (),
                {
                    "source_platform": "bili",
                    "source_id": "BV1xx411c7mD",
                    "cache_key": "video:bili:BV1xx411c7mD",
                    "title": "正常标题",
                    "summary": "有种出来对线较量",
                },
            )()
            out_main = await adapter.maybe_comment_on_browsed_video(bad_report)
            self.assertFalse(getattr(out_main, "ok", True))
            self.assertEqual(getattr(out_main, "status", ""), "rejected")
            self.assertEqual(adapter.list_pending_approvals(), [])
            self.assertEqual(adapter.rate_limiter.quota_summary()["used_day"], 0)

    async def test_bili_adapter_close_is_idempotent_and_stops_polling(self) -> None:
        class _ClosableClient:
            def __init__(self) -> None:
                self.close_calls = 0

            async def aclose(self) -> None:
                self.close_calls += 1

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = SimpleNamespace(
                runtime_dir=root / "runtime",
                bili_credentials_path=root / "credentials.json",
                bili_dry_run=True,
                bili_comment_mode="at_only",
                enable_bilibili_adapter=True,
                bili_allowed_video_oids=set(),
                bili_allowed_user_mids=set(),
            )
            client = _ClosableClient()
            adapter = BilibiliAdapter(
                cfg,
                object(),
                client=client,
                auth=BiliAuthManager(cfg.bili_credentials_path),
                send_delay_range=(0.0, 0.0),
            )
            await adapter.close()
            await adapter.close()
            self.assertTrue(adapter._stop_event.is_set())
            self.assertEqual(client.close_calls, 1)

    async def test_minimal_adapter_host_port_with_explicit_runtime_repo_and_sleep_hours(
        self,
    ) -> None:
        class _MinimalBiliHost:
            __slots__ = ("adapters", "events")

            def __init__(self) -> None:
                self.adapters: list[ChannelAdapter] = []
                self.events: list[tuple[IncomingMessage, ChannelAdapter]] = []

            def register_adapter(self, adapter: ChannelAdapter) -> None:
                self.adapters.append(adapter)

            async def handle_incoming(self, msg: IncomingMessage, adapter: ChannelAdapter) -> None:
                self.events.append((msg, adapter))

        class _SingleAtClient:
            def __init__(self) -> None:
                self.notifs = [
                    BiliAtNotification(
                        notify_id=88001,
                        rpid=88001,
                        root_rpid=0,
                        parent_rpid=88001,
                        oid=654321,
                        bvid="BV1xx411c7mD",
                        video_title="窄接口测试视频",
                        sender_mid="555001",
                        sender_name="友善观众",
                        content="@暮暮 窄接口测试",
                        created_at=1_700_000_200,
                    )
                ]

            async def get_at_notifications(self, *, limit: int = 20) -> list[BiliAtNotification]:
                del limit
                return list(self.notifs)

            async def get_reply_notifications(self, *, limit: int = 20) -> list[Any]:
                del limit
                return []

        host = _MinimalBiliHost()
        self.assertIsInstance(host, AdapterHostPort)
        self.assertFalse(hasattr(host, "memory"))
        self.assertFalse(hasattr(host, "state_engine"))
        self.assertFalse(hasattr(host, "changelog"))

        with make_test_env() as env:
            rules_path = env.root / "provocation.txt"
            rules_path.write_text("flame_bait | keywords | 0.85 | 出来对线\n", encoding="utf-8")
            env_path = env.root / ".env"
            env_path.write_text(
                "ENABLE_BILIBILI_ADAPTER=true\nBILI_COMMENT_MODE=at_only\nBILI_DRY_RUN=true\n"
                "BILI_ALLOWED_USER_MIDS=555001\nBILI_ALLOWED_VIDEO_OIDS=BV1xx411c7mD\n",
                encoding="utf-8",
            )
            cfg = Settings(
                env_path=env_path,
                runtime_dir=env.root / "runtime",
                provocation_rules_path=rules_path,
            )
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(
                    sessdata="sess_test",
                    bili_jct="csrf_test",
                    dede_user_id="888999",
                    refresh_token="ref_test",
                )
            )
            adapter = BilibiliAdapter(
                cfg,
                host,
                client=_SingleAtClient(),
                auth=auth,
                runtime_state_repo=env.store.runtime_state,
                sleep_hours=(2, 6),
                send_delay_range=(0.0, 0.0),
            )
            self.assertEqual(host.adapters, [adapter])
            self.assertIs(adapter.runtime_state_repo, env.store.runtime_state)
            self.assertEqual(adapter.polling_runner.sleep_hours, (2, 6))

            dispatched = await adapter.poll_once()
            self.assertEqual(dispatched, 1)
            self.assertEqual(len(host.events), 1)
            incoming, source_adapter = host.events[0]
            self.assertEqual(incoming.platform, "bilibili")
            self.assertTrue(incoming.session_id.startswith("bilibili:thread:"))
            self.assertIs(source_adapter, adapter)

            # 支持 callable 形式注入 sleep_hours
            host_callable = _MinimalBiliHost()
            adapter_callable = BilibiliAdapter(
                cfg,
                host_callable,
                client=_SingleAtClient(),
                auth=auth,
                runtime_state_repo=env.store.runtime_state,
                sleep_hours=lambda: (3, 7),
                send_delay_range=(0.0, 0.0),
            )
            self.assertEqual(host_callable.adapters, [adapter_callable])
            self.assertEqual(adapter_callable.polling_runner.sleep_hours, (3, 7))


if __name__ == "__main__":
    unittest.main()
