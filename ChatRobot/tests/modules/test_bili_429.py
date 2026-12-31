"""B 站 429 分类、Retry-After 限幅、凭证续期保护、脱敏告警冷却、412 回归与路径收口单测。"""

from __future__ import annotations

import logging
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import httpx

import main as app_main
import tests  # noqa: F401
from adapters.bilibili import (
    BiliApprovalStore,
    BilibiliAdapter,
    BiliSendResult,
    BiliThreadStore,
)
from adapters.common import ProcessedEventStore, RateLimitConfig, SlidingWindowRateLimiter
from core.config import PROVOCATION_RULES_PATH, Settings
from core.memory import MemoryStore, OutboundIntentStatus, apply_migrations, backup_database
from core.memory.migrations import _V5_BASELINE_DDL_STATEMENTS
from core.path_policy import resolve_backup_dir, resolve_log_file_paths
from core.simulation import ProvocationFilter
from integrations.bilibili import (
    BiliAuthManager,
    BilibiliClient,
    BiliCredentials,
)
from integrations.bilibili.client import DEFAULT_WRITE_RATE_LIMIT_BACKOFF_SECONDS
from integrations.common import (
    ReadOnlyAccessError,
    ReadOnlyRateLimitConfig,
    ReadOnlyRequestExecutor,
)
from integrations.common.readonly import (
    extract_retry_after_seconds,
    parse_retry_after_seconds,
)
from platform_constants import BILI_SOURCE_PLATFORM
from tests.support import make_test_env


class _StubBrain:
    def __init__(self, memory: MemoryStore | None = None) -> None:
        self.memory = memory

    def register_adapter(self, adapter: Any) -> None:
        del adapter


async def _noop_sleep(_: float) -> None:
    return None


class TestRetryAfterAndReadOnly429(unittest.IsolatedAsyncioTestCase):
    def test_parse_retry_after_clamps_integers_and_http_date(self) -> None:
        base_now = datetime(2026, 12, 31, 3, 0, 0, tzinfo=UTC)
        now_ts = base_now.timestamp()

        self.assertEqual(parse_retry_after_seconds("0"), 1)
        self.assertEqual(parse_retry_after_seconds("-42"), 1)
        self.assertEqual(parse_retry_after_seconds("1"), 1)
        self.assertEqual(parse_retry_after_seconds("45"), 45)
        self.assertEqual(parse_retry_after_seconds("1.2"), 2)
        self.assertEqual(parse_retry_after_seconds("99999"), 3600)
        self.assertIsNone(parse_retry_after_seconds(None))
        self.assertIsNone(parse_retry_after_seconds(""))
        self.assertIsNone(parse_retry_after_seconds("not-a-number"))
        self.assertIsNone(parse_retry_after_seconds("nan"))
        self.assertIsNone(parse_retry_after_seconds("inf"))

        future_120 = format_datetime(base_now + timedelta(seconds=120), usegmt=True)
        past_date = format_datetime(base_now - timedelta(seconds=60), usegmt=True)
        far_future = format_datetime(base_now + timedelta(days=5), usegmt=True)

        self.assertEqual(parse_retry_after_seconds(future_120, now_wall_ts=now_ts), 120)
        self.assertEqual(parse_retry_after_seconds(past_date, now_wall_ts=now_ts), 1)
        self.assertEqual(parse_retry_after_seconds(far_future, now_wall_ts=now_ts), 3600)

        self.assertEqual(
            extract_retry_after_seconds({"Retry-After": "99999"}, now_wall_ts=now_ts),
            3600,
        )
        self.assertEqual(
            extract_retry_after_seconds(httpx.Headers({"retry-after": "0"}), now_wall_ts=now_ts),
            1,
        )
        self.assertIsNone(extract_retry_after_seconds({}))

    async def test_readonly_http_429_is_not_412_and_clamps_retry_after(self) -> None:
        base_now = datetime(2026, 12, 31, 3, 0, 0, tzinfo=UTC)
        now_ts = base_now.timestamp()
        http_date_header = format_datetime(base_now + timedelta(seconds=90), usegmt=True)

        cases: list[tuple[dict[str, str], float]] = [
            ({"Retry-After": "0"}, 1.0),
            ({"Retry-After": "99999"}, 3600.0),
            ({"Retry-After": http_date_header}, 90.0),
            ({}, 1.5),  # missing Retry-After falls back to endpoint backoff
            ({"Retry-After": "garbage-value"}, 1.5),
        ]

        for headers, expected_retry_after in cases:
            executor = ReadOnlyRequestExecutor(
                config=ReadOnlyRateLimitConfig(
                    min_interval_seconds=0.0,
                    max_requests=100,
                    max_retries=0,
                    initial_backoff_seconds=1.5,
                    max_backoff_seconds=5.0,
                    risk_failure_threshold=2,
                ),
                wall_clock=lambda: now_ts,
                sleep=_noop_sleep,
            )

            def _handler(
                request: httpx.Request,
                hdrs: dict[str, str] = headers,
            ) -> httpx.Response:
                return httpx.Response(
                    429,
                    request=request,
                    headers=hdrs,
                    text="RAW_SECRET_BODY_SHOULD_NOT_PROPAGATE",
                )

            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
                client = BilibiliClient(http_client=http_client, readonly_executor=executor)
                # Repeating 3 times (> risk_failure_threshold=2) MUST NOT trip the 412 breaker
                for _ in range(3):
                    with self.assertRaises(ReadOnlyAccessError) as ctx:
                        await client.get_video_info("BV1xx411c7mD")
                    exc = ctx.exception
                    self.assertEqual(exc.category, "http_429_rate_limit")
                    self.assertEqual(exc.status_code, 429)
                    self.assertFalse(exc.risk)
                    self.assertEqual(exc.retry_after_seconds, expected_retry_after)
                    self.assertNotIn("RAW_SECRET_BODY", str(exc))
                summary = executor.breaker.state_summary()
                self.assertFalse(summary["open"])
                self.assertEqual(summary["risk_failures"], 0)

    async def test_readonly_http_429_sleeps_small_retry_after_and_skips_long_sleep(self) -> None:
        slept: list[float] = []

        async def _record_sleep(sec: float) -> None:
            slept.append(sec)

        attempts = 0

        def _small_retry_handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(429, request=request, headers={"Retry-After": "2"})
            return httpx.Response(
                200,
                request=request,
                json={"code": 0, "data": {"bvid": "BV1xx411c7mD", "aid": 10, "cid": 20}},
            )

        executor = ReadOnlyRequestExecutor(
            config=ReadOnlyRateLimitConfig(
                min_interval_seconds=0.0,
                max_requests=100,
                max_retries=1,
                initial_backoff_seconds=0.5,
                max_backoff_seconds=5.0,
            ),
            sleep=_record_sleep,
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_small_retry_handler)
        ) as http_client:
            client = BilibiliClient(http_client=http_client, readonly_executor=executor)
            info = await client.get_video_info("BV1xx411c7mD")
            self.assertEqual(info.aid, 10)
            self.assertEqual(slept, [2.0])

        # Long Retry-After (> max_backoff_seconds) raises immediately with clamped value
        slept.clear()
        long_attempts = 0

        def _long_retry_handler(request: httpx.Request) -> httpx.Response:
            nonlocal long_attempts
            long_attempts += 1
            return httpx.Response(429, request=request, headers={"Retry-After": "99999"})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_long_retry_handler)
        ) as http_client:
            client = BilibiliClient(http_client=http_client, readonly_executor=executor)
            with self.assertRaises(ReadOnlyAccessError) as ctx:
                await client.get_video_info("BV1xx411c7mD")
            self.assertEqual(ctx.exception.category, "http_429_rate_limit")
            self.assertEqual(ctx.exception.retry_after_seconds, 3600.0)
            self.assertEqual(long_attempts, 1)
            self.assertEqual(slept, [])

    async def test_readonly_api_code_429_uses_endpoint_backoff_without_tripping_breaker(
        self,
    ) -> None:
        executor = ReadOnlyRequestExecutor(
            config=ReadOnlyRateLimitConfig(
                min_interval_seconds=0.0,
                max_requests=100,
                max_retries=0,
                initial_backoff_seconds=2.5,
                max_backoff_seconds=5.0,
                risk_failure_threshold=2,
            ),
            sleep=_noop_sleep,
        )

        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                request=request,
                json={"code": 429, "message": "API_SECRET_MSG_DO_NOT_LEAK"},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
            client = BilibiliClient(http_client=http_client, readonly_executor=executor)
            for _ in range(3):
                with self.assertRaises(ReadOnlyAccessError) as ctx:
                    await client.get_video_info("BV1xx411c7mD")
                self.assertEqual(ctx.exception.category, "api_429_rate_limit")
                self.assertEqual(ctx.exception.status_code, 200)
                self.assertFalse(ctx.exception.risk)
                self.assertEqual(ctx.exception.retry_after_seconds, 2.5)
                self.assertNotIn("API_SECRET_MSG", str(ctx.exception))
            self.assertFalse(executor.breaker.state_summary()["open"])
            self.assertEqual(executor.breaker.state_summary()["risk_failures"], 0)


class TestBiliClientAndAuth429(unittest.IsolatedAsyncioTestCase):
    async def test_post_comment_classifies_http_429_and_api_429_never_as_success_or_412(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth = BiliAuthManager(Path(td) / "creds.json")
            auth.save_credentials(BiliCredentials("SESS_SECRET", "CSRF_SECRET", "9001", "REF_TOK"))

            def _make_client(handler: Any) -> httpx.AsyncClient:
                return httpx.AsyncClient(transport=httpx.MockTransport(handler))

            # HTTP 429 with Retry-After: 0 -> clamped to 1
            async with _make_client(
                lambda req: httpx.Response(
                    429, request=req, headers={"Retry-After": "0"}, text="BODY_LEAK_1"
                )
            ) as hc:
                res = await BilibiliClient(auth=auth, http_client=hc).post_comment(
                    oid=123, message="hi"
                )
                self.assertFalse(res.ok)
                self.assertTrue(res.rate_limited)
                self.assertEqual(res.http_status, 429)
                self.assertEqual(res.code, 429)
                self.assertEqual(res.error_category, "http_429_rate_limit")
                self.assertEqual(res.retry_after_seconds, 1)
                self.assertNotIn("BODY_LEAK_1", res.message)

            # HTTP 429 with Retry-After: 99999 -> clamped to 3600
            async with _make_client(
                lambda req: httpx.Response(429, request=req, headers={"Retry-After": "99999"})
            ) as hc:
                res = await BilibiliClient(auth=auth, http_client=hc).post_comment(
                    oid=123, message="hi"
                )
                self.assertFalse(res.ok)
                self.assertEqual(res.error_category, "http_429_rate_limit")
                self.assertEqual(res.retry_after_seconds, 3600)

            # HTTP 429 without Retry-After -> endpoint backoff
            async with _make_client(lambda req: httpx.Response(429, request=req)) as hc:
                res = await BilibiliClient(auth=auth, http_client=hc).post_comment(
                    oid=123, message="hi"
                )
                self.assertFalse(res.ok)
                self.assertEqual(res.error_category, "http_429_rate_limit")
                self.assertEqual(res.retry_after_seconds, DEFAULT_WRITE_RATE_LIMIT_BACKOFF_SECONDS)

            # API code 429 on HTTP 200 -> api_429_rate_limit
            async with _make_client(
                lambda req: httpx.Response(
                    200, request=req, json={"code": 429, "message": "RAW_API_BODY_LEAK"}
                )
            ) as hc:
                res = await BilibiliClient(auth=auth, http_client=hc).post_comment(
                    oid=123, message="hi"
                )
                self.assertFalse(res.ok)
                self.assertTrue(res.rate_limited)
                self.assertEqual(res.http_status, 200)
                self.assertEqual(res.code, 429)
                self.assertEqual(res.error_category, "api_429_rate_limit")
                self.assertEqual(res.retry_after_seconds, DEFAULT_WRITE_RATE_LIMIT_BACKOFF_SECONDS)
                self.assertNotIn("RAW_API_BODY_LEAK", res.message)

    async def test_credential_check_and_refresh_429_never_clears_or_overwrites_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cred_path = Path(td) / "bili_credentials.json"
            auth = BiliAuthManager(cred_path)
            original = BiliCredentials(
                sessdata="KEEP_SESS_VAL",
                bili_jct="KEEP_CSRF_VAL",
                dede_user_id="777888",
                refresh_token="KEEP_REFRESH_VAL",
                updated_at=1_700_000_000,
            )
            auth.save_credentials(original)
            raw_before = cred_path.read_bytes()
            mtime_before = cred_path.stat().st_mtime_ns

            # 1. Cookie check HTTP 429 (with Retry-After: 99999 -> clamped 3600)
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(429, request=req, headers={"Retry-After": "99999"})
                )
            ) as client:
                needed, reason = await auth.check_cookie_refresh_needed(client)
                self.assertFalse(needed)
                self.assertEqual(reason, "credential_rate_limited")

                res = await auth.refresh_credentials(client, force=False)
                self.assertFalse(res.ok)
                self.assertTrue(res.rate_limited)
                self.assertTrue(res.credentials_present)
                self.assertEqual(res.reason_category, "credential_rate_limited")
                self.assertEqual(res.retry_after_seconds, 3600)
                self.assertEqual(res.http_status, 429)

            # 2. Cookie check API code 429
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        200, request=req, json={"code": 429, "message": "too many requests"}
                    )
                )
            ) as client:
                needed, reason = await auth.check_cookie_refresh_needed(client)
                self.assertFalse(needed)
                self.assertEqual(reason, "credential_rate_limited")

                res = await auth.refresh_credentials(client, force=False)
                self.assertFalse(res.ok)
                self.assertEqual(res.reason_category, "credential_rate_limited")
                self.assertIsNone(res.retry_after_seconds)
                self.assertEqual(res.http_status, 200)

            # 3. Forced refresh HTTP 429 (Retry-After: 0 -> clamped 1)
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(429, request=req, headers={"Retry-After": "0"})
                )
            ) as client:
                res = await auth.refresh_credentials(client, force=True)
                self.assertFalse(res.ok)
                self.assertEqual(res.reason_category, "credential_rate_limited")
                self.assertEqual(res.retry_after_seconds, 1)
                self.assertEqual(res.http_status, 429)

            # 4. Forced refresh API code 429
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, request=req, json={"code": 429})
                )
            ) as client:
                res = await auth.refresh_credentials(client, force=True)
                self.assertFalse(res.ok)
                self.assertEqual(res.reason_category, "credential_rate_limited")
                self.assertIsNone(res.retry_after_seconds)
                self.assertEqual(res.http_status, 200)

            # File bytes, mtime, and loaded credentials are completely untouched
            self.assertEqual(cred_path.read_bytes(), raw_before)
            self.assertEqual(cred_path.stat().st_mtime_ns, mtime_before)
            reloaded = auth.load_credentials()
            self.assertIsNotNone(reloaded)
            assert reloaded is not None
            self.assertEqual(reloaded.sessdata, "KEEP_SESS_VAL")
            self.assertEqual(reloaded.refresh_token, "KEEP_REFRESH_VAL")


class TestBiliAdapter429AlertsAnd412Regression(unittest.IsolatedAsyncioTestCase):
    async def test_approve_429_never_marks_sent_never_opens_412_breaker_and_dedups_alerts(
        self,
    ) -> None:
        secret_sess = "SUPER_SECRET_SESSDATA_XYZ"
        secret_csrf = "SUPER_SECRET_BILI_JCT_XYZ"
        secret_refresh = "SUPER_SECRET_REFRESH_XYZ"
        secret_uid = "888777666"
        secret_body = "SENSITIVE_UPSTREAM_RESPONSE_BODY_LEAK"
        secret_hdr = "X-Secret-Trace-Leak-999"

        now_holder = [1_765_000_000.0]
        alerts: list[str] = []
        mode = ["http_429"]

        def _transport(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/x/v2/reply/add" in url:
                if mode[0] == "http_429":
                    return httpx.Response(
                        429,
                        request=request,
                        headers={"Retry-After": "120", "X-Debug": secret_hdr},
                        text=secret_body,
                    )
                if mode[0] == "api_429":
                    return httpx.Response(
                        200,
                        request=request,
                        headers={"X-Debug": secret_hdr},
                        json={"code": 429, "message": secret_body},
                    )
                if mode[0] == "http_412":
                    return httpx.Response(412, request=request, text="Risk Blocked")
            if "/x/passport-login/web/cookie/info" in url:
                return httpx.Response(
                    429,
                    request=request,
                    headers={"Retry-After": "75", "X-Debug": secret_hdr},
                    text=secret_body,
                )
            if "/x/msgfeed/at" in url:
                return httpx.Response(
                    429,
                    request=request,
                    headers={"Retry-After": "45", "X-Debug": secret_hdr},
                    text=secret_body,
                )
            if "/x/web-interface/view" in url:
                return httpx.Response(
                    200,
                    request=request,
                    json={"code": 429, "message": secret_body},
                )
            return httpx.Response(200, request=request, json={"code": 0, "data": {}})

        with make_test_env() as env:
            env_path = env.root / ".env"
            env_path.write_text(
                "\n".join(
                    [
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
            cfg = Settings(
                env_path=env_path,
                runtime_dir=env.root / "runtime",
                provocation_rules_path=PROVOCATION_RULES_PATH,
            )
            auth = BiliAuthManager(cfg.bili_credentials_path)
            auth.save_credentials(
                BiliCredentials(
                    sessdata=secret_sess,
                    bili_jct=secret_csrf,
                    dede_user_id=secret_uid,
                    refresh_token=secret_refresh,
                )
            )
            cred_bytes_before = cfg.bili_credentials_path.read_bytes()

            executor = ReadOnlyRequestExecutor(
                config=ReadOnlyRateLimitConfig(
                    min_interval_seconds=0.0,
                    max_requests=100,
                    max_retries=0,
                    initial_backoff_seconds=5.0,
                    max_backoff_seconds=10.0,
                ),
                sleep=_noop_sleep,
            )
            async with httpx.AsyncClient(transport=httpx.MockTransport(_transport)) as http_client:
                bili_client = BilibiliClient(
                    auth=auth,
                    http_client=http_client,
                    readonly_executor=executor,
                )
                adapter = BilibiliAdapter(
                    cfg,
                    _StubBrain(env.store),
                    client=bili_client,
                    auth=auth,
                    thread_store=BiliThreadStore(cfg.runtime_dir / "threads.json"),
                    approval_store=BiliApprovalStore(
                        cfg.runtime_dir / "approvals.json",
                        clock=lambda: now_holder[0],
                    ),
                    dedup_store=ProcessedEventStore(cfg.runtime_dir / "dedup.json"),
                    rate_limiter=SlidingWindowRateLimiter(
                        RateLimitConfig(
                            min_global_interval_seconds=0.0,
                            max_per_hour=20,
                            max_per_day=50,
                            per_user_cooldown_seconds=0.0,
                            per_user_max_per_day=20,
                            per_target_max_per_day=20,
                            per_thread_max_total=5,
                        )
                    ),
                    provocation_filter=ProvocationFilter(PROVOCATION_RULES_PATH),
                    on_risk_alert=alerts.append,
                    send_delay_range=(0.0, 0.0),
                    wall_clock=lambda: now_holder[0],
                    local_date_fn=lambda _ts: "2026-12-31",
                    rate_limit_alert_cooldown_seconds=300.0,
                )

                # 1. Three consecutive HTTP 429s on approve_pending_comment (> max_consecutive_failures=2)
                for idx in range(3):
                    item = adapter.approval_store.enqueue(
                        kind="reply",
                        oid=654321,
                        root=1000 + idx,
                        parent=1000 + idx,
                        sender_mid="555001",
                        text=f"正常技术讨论回复 {idx}",
                        cache_key="video:bili:BV1xx411c7mD",
                        public_token=f"bili-thread-tok-{idx}",
                        now_ts=int(now_holder[0]),
                    )
                    assert item is not None
                    res = await adapter.approve_pending_comment(
                        item.approval_id,
                        now_ts=int(now_holder[0]),
                    )
                    self.assertFalse(res.ok)
                    self.assertTrue(res.is_rate_limited)
                    self.assertEqual(res.status, "http_429_rate_limit")
                    self.assertEqual(res.error_category, "http_429_rate_limit")
                    self.assertEqual(res.retry_after_seconds, 120)
                    self.assertEqual(res.item_status, "failed")
                    intent = env.store.runtime_state.get_outbound_intent(
                        f"bili_approval:{item.approval_id}"
                    )
                    self.assertIsNotNone(intent)
                    assert intent is not None
                    self.assertEqual(intent.status, OutboundIntentStatus.FAILED)
                    self.assertEqual(intent.error_category, "http_429_rate_limit")

                # Cooldown deduplicated 3 HTTP 429s into 1 alert, and 412 breaker stayed CLOSED
                self.assertEqual(len(alerts), 1)
                self.assertIn("http_429_rate_limit", alerts[0])
                self.assertIn("comment_post", alerts[0])
                self.assertIn("HTTP=429", alerts[0])
                self.assertIn("退避=120s", alerts[0])

                snap = adapter.get_risk_status_snapshot(now_ts=int(now_holder[0]))
                self.assertFalse(snap.breaker_open)
                self.assertEqual(snap.daily_quota_used, 0)
                self.assertFalse(adapter.circuit_breaker.is_open(now_holder[0]))

                # 2. API code 429 on approve_pending_comment emits its own per-category alert
                mode[0] = "api_429"
                item_api = adapter.approval_store.enqueue(
                    kind="reply",
                    oid=654321,
                    root=2001,
                    parent=2001,
                    sender_mid="555001",
                    text="另一条技术回复",
                    cache_key="video:bili:BV1xx411c7mD",
                    public_token="bili-thread-tok-api",
                    now_ts=int(now_holder[0]),
                )
                assert item_api is not None
                res_api = await adapter.approve_pending_comment(
                    item_api.approval_id,
                    now_ts=int(now_holder[0]),
                )
                self.assertFalse(res_api.ok)
                self.assertTrue(res_api.is_rate_limited)
                self.assertEqual(res_api.status, "api_429_rate_limit")
                self.assertEqual(res_api.error_category, "api_429_rate_limit")
                self.assertEqual(
                    res_api.retry_after_seconds, DEFAULT_WRITE_RATE_LIMIT_BACKOFF_SECONDS
                )
                self.assertEqual(len(alerts), 2)
                self.assertIn("api_429_rate_limit", alerts[1])
                self.assertIn("HTTP=200", alerts[1])
                self.assertFalse(
                    adapter.get_risk_status_snapshot(now_ts=int(now_holder[0])).breaker_open
                )

                # 3. maybe_comment_on_browsed_video on API 429 returns BiliSendResult(False, "api_429_rate_limit")
                # and is deduplicated within api_429_rate_limit cooldown
                browse_res = await adapter.maybe_comment_on_browsed_video(
                    SimpleNamespace(
                        source_platform=BILI_SOURCE_PLATFORM,
                        source_id="BV1xx411c7mD",
                        title="测试视频",
                        summary="客观总结",
                    )
                )
                self.assertIsInstance(browse_res, BiliSendResult)
                assert isinstance(browse_res, BiliSendResult)
                self.assertFalse(browse_res.ok)
                self.assertTrue(browse_res.is_rate_limited)
                self.assertEqual(browse_res.status, "api_429_rate_limit")
                self.assertEqual(browse_res.error_category, "api_429_rate_limit")
                self.assertEqual(len(alerts), 2)  # deduplicated within cooldown

                # 4. poll_once on HTTP 429 returns 0 and is deduplicated within http_429_rate_limit cooldown
                self.assertEqual(await adapter.poll_once(), 0)
                self.assertEqual(len(alerts), 2)

                # 5. Credential refresh 429 emits per-category credential_rate_limited alert without cookie-expired text
                cred_res = await adapter.refresh_credentials_if_needed(force=False)
                self.assertFalse(cred_res.ok)
                self.assertEqual(cred_res.reason_category, "credential_rate_limited")
                self.assertEqual(cred_res.retry_after_seconds, 75)
                self.assertEqual(len(alerts), 3)
                self.assertIn("credential_rate_limited", alerts[2])
                self.assertIn("credential_refresh", alerts[2])
                self.assertIn("HTTP=429", alerts[2])
                self.assertIn("退避=75s", alerts[2])
                self.assertNotIn("重新登录", alerts[2])
                self.assertEqual(cfg.bili_credentials_path.read_bytes(), cred_bytes_before)

                # 6. Advancing wall clock past 300s cooldown allows http_429_rate_limit alert again
                now_holder[0] += 301.0
                self.assertEqual(await adapter.poll_once(), 0)
                self.assertEqual(len(alerts), 4)
                self.assertIn("http_429_rate_limit", alerts[3])
                self.assertIn("reply_at_notifications", alerts[3])
                self.assertIn("退避=45s", alerts[3])

                # 7. Verify ZERO sensitive leaks across ALL alerts
                for alert in alerts:
                    for secret in (
                        secret_sess,
                        secret_csrf,
                        secret_refresh,
                        secret_uid,
                        secret_body,
                        secret_hdr,
                    ):
                        self.assertNotIn(secret, alert)

                # 8. Regression: HTTP 412 STILL triggers 412 status and opens persistent 6h breaker!
                mode[0] = "http_412"
                item_412 = adapter.approval_store.enqueue(
                    kind="reply",
                    oid=654321,
                    root=3001,
                    parent=3001,
                    sender_mid="555001",
                    text="触发412回归测试",
                    cache_key="video:bili:BV1xx411c7mD",
                    public_token="bili-thread-tok-412",
                    now_ts=int(now_holder[0]),
                )
                assert item_412 is not None
                res_412 = await adapter.approve_pending_comment(
                    item_412.approval_id,
                    now_ts=int(now_holder[0]),
                )
                self.assertFalse(res_412.ok)
                self.assertFalse(res_412.is_rate_limited)
                self.assertEqual(res_412.status, "http_412")
                self.assertTrue(
                    adapter.get_risk_status_snapshot(now_ts=int(now_holder[0])).breaker_open
                )
                self.assertTrue(adapter.circuit_breaker.is_open(now_holder[0]))


class TestPathPolicyConsolidation(unittest.TestCase):
    def test_main_setup_logging_uses_path_policy_log_file_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            raw_logs = Path(td) / "sub" / ".." / "logs"
            expected = resolve_log_file_paths(raw_logs)
            isolated_logger = logging.getLogger("muai.test.path_policy_logging")
            isolated_logger.handlers.clear()
            try:
                app_main._setup_logging(
                    raw_logs,
                    enable_file_handlers=True,
                    target_logger=isolated_logger,
                )
                file_paths = {
                    Path(h.baseFilename).resolve(strict=False)
                    for h in isolated_logger.handlers
                    if isinstance(h, logging.FileHandler)
                }
                self.assertEqual(
                    file_paths,
                    {expected.bot_log, expected.error_log, expected.http_log},
                )
            finally:
                for handler in list(isolated_logger.handlers):
                    isolated_logger.removeHandler(handler)
                    handler.close()

    def test_migrations_pre_upgrade_backup_uses_path_policy_and_connection_backup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "instance_demo" / "memory.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "CREATE TABLE schema_version "
                    "(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at INTEGER NOT NULL)"
                )
                for stmt in _V5_BASELINE_DDL_STATEMENTS:
                    conn.execute(stmt)
                conn.execute(
                    "INSERT INTO schema_version (version, name, applied_at) VALUES (5, 'v5', 1)"
                )
                conn.commit()

                with mock.patch(
                    "core.memory.migrations.backup_database",
                    wraps=backup_database,
                ) as spy_backup:
                    new_ver = apply_migrations(conn)
                    self.assertGreaterEqual(new_ver, 9)
                    self.assertEqual(spy_backup.call_count, 1)
                    backup_path = Path(spy_backup.call_args.args[1])

                expected_dir, expected_stem = resolve_backup_dir(db_path)
                self.assertEqual(backup_path.parent, expected_dir)
                self.assertTrue(backup_path.name.startswith(f"{expected_stem}_"))
                self.assertTrue(backup_path.name.endswith(f"_from_v5_to_v{new_ver}.db"))
                self.assertTrue(backup_path.is_file())
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
