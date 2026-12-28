"""Phase 3 离线测试：B 站公开线程归属、路人回复与自主评论边界。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from adapters.bilibili import BilibiliAdapter, BiliThreadStore
from adapters.common import ProcessedEventStore, RateLimitConfig, SlidingWindowRateLimiter
from integrations.bilibili import (
    BiliAuthManager,
    BilibiliClient,
    BiliCredentials,
    BiliPostCommentResult,
    BiliReplyNotification,
    BiliVideoInfo,
)


class _Brain:
    def __init__(self) -> None:
        self.incoming: list[Any] = []
        self.adapter: Any = None

    def register_adapter(self, adapter: Any) -> None:
        self.adapter = adapter

    async def handle_incoming(self, incoming: Any, adapter: Any) -> None:
        self.incoming.append(incoming)
        await adapter.send_text(
            target_id=incoming.target_id,
            text="路人回复已进入所属线程",
            is_private=False,
            reply_message_id=incoming.reply_message_id,
        )


class _WriteFreeClient:
    def __init__(self) -> None:
        self.post_calls = 0
        self.reply_notifications: list[BiliReplyNotification] = []

    async def get_video_info(self, source_id: str) -> BiliVideoInfo:
        return BiliVideoInfo(
            bvid=source_id,
            aid=123456,
            cid=1,
            title="测试视频",
            author="测试 UP 主",
            description="",
            duration_sec=60,
        )

    async def get_user_name(self, mid: str) -> str | None:
        return "公开主人"

    async def get_at_notifications(self, *, limit: int = 20) -> list[Any]:
        return []

    async def get_reply_notifications(self, *, limit: int = 20) -> list[BiliReplyNotification]:
        return self.reply_notifications[:limit]

    async def post_comment(self, **kwargs: Any) -> Any:
        self.post_calls += 1
        raise AssertionError("演练模式不应调用发评接口")

    async def aclose(self) -> None:
        return None


def _make_cfg(root: Path, *, mode: str = "reply_and_at") -> Any:
    return SimpleNamespace(
        runtime_dir=root / "runtime",
        bili_credentials_path=root / "runtime" / "bili_credentials.json",
        bili_dry_run=True,
        bili_comment_mode=mode,
        enable_bilibili_adapter=True,
        bili_owner_uid="424242",
        bili_allowed_video_oids={"BV1xx411c7mD"},
        bili_allowed_user_mids=set(),
        bili_approval_ttl_seconds=21600,
    )


class TestPhase3PublicInteraction(unittest.IsolatedAsyncioTestCase):
    async def test_thread_store_is_atomic_bounded_and_restores_opaque_token(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "bili_thread_store.json"
            store = BiliThreadStore(path, max_history=1)
            ref = store.register(
                oid=100,
                bot_rpid=200,
                root_rpid=200,
                parent_rpid=200,
                cache_key="video:bili:BV1xx411c7mD",
                public_token="bili-thread-test-token",
                created_at=123,
            )
            self.assertIsNotNone(ref)
            assert ref is not None
            self.assertNotIn("100", ref.public_token)
            self.assertIs(store.resolve_public_token(ref.public_token), ref)
            self.assertIs(store.owns(100, 200, 201), ref)

            restored = BiliThreadStore(path, max_history=1)
            snapshot = restored.snapshot()
            self.assertEqual(len(snapshot["threads"]), 1)
            self.assertEqual(restored.get(200), ref)
            self.assertEqual(snapshot["threads"][0]["cache_key"], "video:bili:BV1xx411c7mD")

    async def test_reply_notifications_parse_thread_fields_and_public_name(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if "/x/msgfeed/reply" in str(request.url):
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "items": [
                                {
                                    "id": 11,
                                    "reply_time": 123,
                                    "user": {"mid": 9, "nickname": "路人"},
                                    "item": {
                                        "type": "reply",
                                        "business_id": 1,
                                        "subject_id": 100,
                                        "root_id": 200,
                                        "source_id": 201,
                                        "target_id": 200,
                                        "source_content": "不用@也来回复",
                                        "root_reply_content": "主评论",
                                        "target_reply_content": "机器人评论",
                                        "title": "测试视频",
                                        "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                                    },
                                }
                            ]
                        },
                    },
                )
            if "/x/space/acc/info" in str(request.url):
                return httpx.Response(200, json={"code": 0, "data": {"name": "公开主人"}})
            return httpx.Response(200, json={"code": 0, "data": {}})

        with tempfile.TemporaryDirectory() as td:
            auth = BiliAuthManager(Path(td) / "credentials.json")
            auth.save_credentials(BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="1"))
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                client = BilibiliClient(auth=auth, http_client=http_client)
                notifications = await client.get_reply_notifications()
                self.assertEqual(len(notifications), 1)
                self.assertEqual(notifications[0].root_rpid, 200)
                self.assertEqual(notifications[0].parent_rpid, 200)
                self.assertEqual(notifications[0].bvid, "BV1xx411c7mD")
                self.assertEqual(await client.get_user_name("424242"), "公开主人")

    async def test_passerby_reply_requires_owned_thread_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="99"))
            client: Any = _WriteFreeClient()
            client.reply_notifications = [
                BiliReplyNotification(
                    notify_id=1,
                    rpid=701,
                    root_rpid=700,
                    parent_rpid=700,
                    oid=123456,
                    bvid="BV1xx411c7mD",
                    sender_mid="77",
                    sender_name="路人",
                    content="不用@机器人也可以回复",
                    created_at=123,
                    root_content="机器人主评论",
                    parent_content="机器人主评论",
                    video_title="测试视频",
                )
            ]
            store = BiliThreadStore(root / "runtime" / "bili_thread_store.json")
            ref = store.register(
                oid=123456,
                bot_rpid=700,
                root_rpid=700,
                parent_rpid=700,
                cache_key="video:bili:BV1xx411c7mD",
                public_token="owned-thread-token",
            )
            self.assertIsNotNone(ref)
            brain = _Brain()
            adapter = BilibiliAdapter(
                cfg,
                brain,
                client=client,
                auth=auth,
                thread_store=store,
                dedup_store=ProcessedEventStore(root / "runtime" / "processed.json"),
                send_delay_range=(0.0, 0.0),
            )
            self.assertEqual(await adapter.poll_once(), 1)
            self.assertEqual(await adapter.poll_once(), 0)
            self.assertEqual(len(brain.incoming), 1)
            self.assertEqual(brain.incoming[0].message_id, "owned-thread-token")
            self.assertEqual(brain.incoming[0].target_id, "owned-thread-token")
            self.assertTrue(brain.incoming[0].is_at_bot)
            self.assertEqual(len(adapter.dry_run_records), 1)
            self.assertEqual(adapter.dry_run_records[0].root, 700)
            self.assertEqual(adapter.dry_run_records[0].parent, 701)
            self.assertEqual(client.post_calls, 0)

    async def test_autonomous_comment_only_dry_runs_for_whitelisted_report(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="99"))
            client: Any = _WriteFreeClient()
            adapter = BilibiliAdapter(
                cfg,
                _Brain(),
                client=client,
                auth=auth,
                rate_limiter=SlidingWindowRateLimiter(
                    RateLimitConfig(
                        min_global_interval_seconds=0,
                        max_per_hour=5,
                        max_per_day=15,
                        per_user_cooldown_seconds=0,
                        per_user_max_per_day=3,
                        per_target_max_per_day=3,
                        per_thread_max_total=1,
                    )
                ),
                send_delay_range=(0.0, 0.0),
            )
            report = SimpleNamespace(
                source_id="BV1xx411c7mD",
                cache_key="video:bili:BV1xx411c7mD",
                title="测试视频",
                summary="这是客观摘要",
            )
            result = await adapter.maybe_comment_on_browsed_video(report)
            self.assertIsNotNone(result)
            self.assertEqual(len(adapter.dry_run_records), 1)
            self.assertIn("@公开主人", adapter.dry_run_records[0].text)
            self.assertIn("这是客观摘要", adapter.dry_run_records[0].text)
            self.assertEqual(client.post_calls, 0)
            self.assertEqual(adapter.thread_store.snapshot()["threads"], [])

    async def test_real_success_records_thread_and_reply_uses_public_token(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)
            cfg.bili_dry_run = False
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(BiliCredentials(sessdata="s", bili_jct="c", dede_user_id="99"))
            client: Any = _WriteFreeClient()
            posted: list[dict[str, Any]] = []

            async def post_comment(**kwargs: Any) -> BiliPostCommentResult:
                posted.append(kwargs)
                return BiliPostCommentResult(
                    ok=True,
                    code=0,
                    http_status=200,
                    rpid=700 + len(posted),
                )

            object.__setattr__(client, "post_comment", post_comment)
            adapter = BilibiliAdapter(
                cfg,
                _Brain(),
                client=client,
                auth=auth,
                rate_limiter=SlidingWindowRateLimiter(
                    RateLimitConfig(
                        min_global_interval_seconds=0,
                        max_per_hour=5,
                        max_per_day=15,
                        per_user_cooldown_seconds=0,
                        per_user_max_per_day=3,
                        per_target_max_per_day=3,
                        per_thread_max_total=1,
                    )
                ),
                send_delay_range=(0.0, 0.0),
            )
            report = SimpleNamespace(
                source_id="BV1xx411c7mD",
                cache_key="video:bili:BV1xx411c7mD",
                title="测试视频",
                summary="这是客观摘要",
            )
            main_enqueued = await adapter.maybe_comment_on_browsed_video(report)
            self.assertEqual(getattr(main_enqueued, "status", None), "pending_approval")
            self.assertEqual(len(posted), 0)
            pending_main = adapter.list_pending_approvals()
            self.assertEqual(len(pending_main), 1)

            main_approved = await adapter.approve_pending_comment(pending_main[0].approval_id)
            self.assertTrue(main_approved.ok)
            self.assertEqual(main_approved.external_id, "701")
            refs = adapter.thread_store.snapshot()["threads"]
            self.assertEqual(len(refs), 1)
            self.assertEqual(refs[0]["bot_rpid"], 701)
            self.assertNotIn("701", refs[0]["public_token"])

            reply_enqueued = await adapter.send_thread_reply(
                public_token=refs[0]["public_token"],
                text="线程内回复",
            )
            self.assertFalse(reply_enqueued.ok)
            self.assertEqual(reply_enqueued.status, "pending_approval")
            self.assertEqual(len(posted), 1)
            pending_reply = adapter.list_pending_approvals()
            self.assertEqual(len(pending_reply), 1)

            reply_approved = await adapter.approve_pending_comment(pending_reply[0].approval_id)
            self.assertTrue(reply_approved.ok)
            self.assertEqual(reply_approved.external_id, "702")
            self.assertEqual(posted[1]["oid"], 123456)
            self.assertEqual(posted[1]["root"], 701)
            self.assertEqual(posted[1]["parent"], 701)


if __name__ == "__main__":
    unittest.main()
