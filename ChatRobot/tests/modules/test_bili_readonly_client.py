"""B 站只读客户端限流、重试、熔断与风控失败分类离线单元测试。"""

from __future__ import annotations

import unittest

import httpx

import tests  # noqa: F401
from integrations.bilibili.client import BilibiliClient
from integrations.common import (
    ReadOnlyAccessError,
    ReadOnlyRateLimitConfig,
    ReadOnlyRequestExecutor,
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


class TestBiliReadOnlyClient(unittest.IsolatedAsyncioTestCase):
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


if __name__ == "__main__":
    unittest.main()
