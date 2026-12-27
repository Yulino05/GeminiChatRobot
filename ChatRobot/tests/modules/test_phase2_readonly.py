"""Phase 2 只读限流、重试、熔断与失败分类测试。"""

from __future__ import annotations

import unittest
from collections.abc import Mapping, Sequence
from types import SimpleNamespace
from typing import Any, cast

import httpx

import tests  # noqa: F401
from adapters.common import (
    ReadOnlyAccessError,
    ReadOnlyRateLimitConfig,
    ReadOnlyRequestExecutor,
)
from core.learning_scheduler import LearningScheduler
from core.media import PreparedImage
from integrations.bilibili.client import BilibiliClient
from skills.video_watcher import VideoWatcherReader
from skills.video_watcher.protocols import (
    BrowseOutcome,
    BrowseStatus,
    SourceComment,
    SourceSearchItem,
    SourceVideo,
    SourceVideoRef,
)


async def _no_sleep(_: float) -> None:
    return None


def _executor(*, retries: int = 0, threshold: int = 3) -> ReadOnlyRequestExecutor:
    return ReadOnlyRequestExecutor(
        config=ReadOnlyRateLimitConfig(
            min_interval_seconds=0,
            max_requests=100,
            max_retries=retries,
            initial_backoff_seconds=0,
            max_backoff_seconds=0,
            risk_failure_threshold=threshold,
            circuit_cooldown_seconds=120,
        ),
        sleep=_no_sleep,
    )


class TestPhase2ReadOnly(unittest.IsolatedAsyncioTestCase):
    async def test_http_412_retries_with_bounded_attempts(self) -> None:
        attempts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(412, request=request)
            return httpx.Response(
                200,
                request=request,
                json={"code": 0, "data": {"bvid": "BV1xx411c7mD", "aid": 1, "cid": 2}},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = BilibiliClient(
                http_client=http_client,
                readonly_executor=_executor(retries=1),
            )
            info = await client.get_video_info("BV1xx411c7mD")
            self.assertEqual(info.aid, 1)
            self.assertEqual(attempts, 2)

    async def test_http_429_is_classified_and_retried(self) -> None:
        attempts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(429, request=request)
            return httpx.Response(
                200,
                request=request,
                json={"code": 0, "data": {"bvid": "BV1xx411c7mD", "aid": 2, "cid": 3}},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = BilibiliClient(
                http_client=http_client,
                readonly_executor=_executor(retries=1),
            )
            info = await client.get_video_info("BV1xx411c7mD")
            self.assertEqual(info.cid, 3)
            self.assertEqual(attempts, 2)

    async def test_risk_circuit_opens_without_mixing_network_failures(self) -> None:
        attempts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(412, request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = BilibiliClient(
                http_client=http_client,
                readonly_executor=_executor(retries=0, threshold=2),
            )
            for _ in range(2):
                with self.assertRaises(ReadOnlyAccessError) as ctx:
                    await client.get_video_info("BV1xx411c7mD")
                self.assertEqual(ctx.exception.category, "http_412")
            with self.assertRaises(ReadOnlyAccessError) as ctx:
                await client.get_video_info("BV1xx411c7mD")
            self.assertEqual(ctx.exception.category, "circuit_open")
            self.assertEqual(attempts, 2)
            self.assertEqual(client.readonly_executor.breaker.state_summary()["risk_failures"], 2)

    async def test_timeout_and_network_failure_are_retryable_but_not_risk_failures(self) -> None:
        attempts = 0

        async def request() -> httpx.Response:
            nonlocal attempts
            attempts += 1
            raise httpx.ConnectError("offline", request=httpx.Request("GET", "https://example.test"))

        executor = _executor(retries=1)
        with self.assertRaises(ReadOnlyAccessError) as ctx:
            await executor.execute(request, operation="test_network")
        self.assertEqual(ctx.exception.category, "network_error")
        self.assertEqual(ctx.exception.attempts, 2)
        self.assertEqual(attempts, 2)
        self.assertEqual(executor.breaker.state_summary()["risk_failures"], 0)

    async def test_empty_comments_are_distinct_from_api_risk_failure(self) -> None:
        def empty_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, request=request, json={"code": 0, "data": {"replies": []}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(empty_handler)) as http_client:
            client = BilibiliClient(http_client=http_client, readonly_executor=_executor())
            self.assertEqual(await client.get_hot_comments(100, limit=8), [])

        def risk_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, request=request, json={"code": -352, "message": "risk"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(risk_handler)) as http_client:
            client = BilibiliClient(http_client=http_client, readonly_executor=_executor())
            with self.assertRaises(ReadOnlyAccessError) as ctx:
                await client.get_hot_comments(100, limit=8)
            self.assertEqual(ctx.exception.category, "risk_code")

    async def test_reader_does_not_write_cache_or_timeline_after_read_failure(self) -> None:
        class _FailingSource:
            async def resolve(self, text: str) -> list[SourceVideoRef]:
                return []

            async def search(self, query: str, *, limit: int = 5) -> list[SourceSearchItem]:
                return []

            async def get_video(self, ref: SourceVideoRef) -> SourceVideo:
                return SourceVideo(ref=ref, title="测试", author="作者")

            async def get_subtitles(self, ref: SourceVideoRef, *, max_chars: int = 4000) -> list[str]:
                raise ReadOnlyAccessError("timeout", "subtitle timeout", retryable=True)

            async def get_comments(self, ref: SourceVideoRef, *, limit: int = 20) -> list[SourceComment]:
                return []

            async def aclose(self) -> None:
                return None

        class _Assets:
            def __init__(self) -> None:
                self.saved = 0

            def get_media_cache(self, key: str) -> None:
                return None

            def save_media_cache(self, key: str, payload: dict[str, object]) -> None:
                self.saved += 1

        class _Timeline:
            def __init__(self) -> None:
                self.writes = 0

            def add_event(self, **kwargs: object) -> None:
                self.writes += 1

        assets = _Assets()
        timeline = _Timeline()

        async def summary(
            prompt: str,
            schema: Mapping[str, Any],
            images: Sequence[PreparedImage],
        ) -> Any:
            return {"summary": "ok", "hooks": []}

        reader = VideoWatcherReader(
            client=cast(Any, _FailingSource()),
            assets=assets,
            timeline=timeline,
            summary_caller=summary,
        )
        with self.assertRaises(ReadOnlyAccessError):
            await reader.read_video(SourceVideoRef("bili", "BV-failure"))
        self.assertEqual(assets.saved, 0)
        self.assertEqual(timeline.writes, 0)

    async def test_empty_browse_result_has_its_own_backoff(self) -> None:
        class _Interests:
            def list_interests(self, **_: object) -> list[object]:
                return [SimpleNamespace(topic="测试主题")]

        class _Memory:
            interests = _Interests()

        class _Cfg:
            enable_bili_auto_browse = True
            bili_auto_browse_interval_hours = 3.0

        class _Brain:
            _bili_browse_failure_until_ts = 0
            _last_bili_browse_ts = 0
            _next_bili_browse_interval_sec = 0.0
            cfg = _Cfg()
            memory = _Memory()

        class _Watcher:
            def __init__(self) -> None:
                self.calls = 0

            async def browse_once(self, topic: str, *, limit: int = 5) -> BrowseOutcome:
                self.calls += 1
                return BrowseOutcome(BrowseStatus.EMPTY)

        brain = _Brain()
        watcher = _Watcher()
        scheduler = LearningScheduler(cast(Any, brain), video_watcher_getter=lambda: watcher)
        self.assertIsNone(await scheduler.run_bili_auto_browse_tick(now_ts=100, force=True))
        self.assertIsNone(await scheduler.run_bili_auto_browse_tick(now_ts=101, force=True))
        self.assertEqual(watcher.calls, 1)
        self.assertIsNone(await scheduler.run_bili_auto_browse_tick(now_ts=1000, force=True))
        self.assertEqual(watcher.calls, 2)


if __name__ == "__main__":
    unittest.main()
