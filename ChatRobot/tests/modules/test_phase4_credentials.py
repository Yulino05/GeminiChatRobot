"""Phase 4 B 站凭证续期离线测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import httpx

from integrations.bilibili import BiliAuthManager, BiliCredentials


class TestPhase4Credentials(unittest.IsolatedAsyncioTestCase):
    async def test_missing_credentials_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth = BiliAuthManager(Path(td) / "credentials.json")
            result = await auth.refresh_credentials(httpx.AsyncClient(), force=True)
            self.assertEqual(result.status, "missing_credentials")
            self.assertFalse(result.ok)

    async def test_refresh_success_saves_only_complete_result(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"code": 0, "data": {"refresh_token": "new_refresh"}},
                headers={
                    "set-cookie": "SESSDATA=new_sess; Path=/, bili_jct=new_csrf; Path=/, DedeUserID=42; Path=/"
                },
            )

        with tempfile.TemporaryDirectory() as td:
            auth = BiliAuthManager(Path(td) / "credentials.json")
            auth.save_credentials(
                BiliCredentials("old_sess", "old_csrf", "42", "old_refresh")
            )
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                result = await auth.refresh_credentials(client, force=True)
            self.assertTrue(result.ok)
            saved = auth.load_credentials()
            self.assertIsNotNone(saved)
            assert saved is not None
            self.assertEqual(saved.sessdata, "new_sess")
            self.assertEqual(saved.refresh_token, "new_refresh")
            self.assertNotIn("new_sess", result.reason)

    async def test_api_rejection_and_network_failure_are_categorized(self) -> None:
        def rejected(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"code": -101, "message": "denied"})

        def offline(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline", request=request)

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "credentials.json"
            auth = BiliAuthManager(path)
            auth.save_credentials(BiliCredentials("s", "c", "42", "refresh"))
            async with httpx.AsyncClient(transport=httpx.MockTransport(rejected)) as client:
                rejected_result = await auth.refresh_credentials(client, force=True)
            self.assertEqual(rejected_result.status, "api_rejected")
            async with httpx.AsyncClient(transport=httpx.MockTransport(offline)) as client:
                offline_result = await auth.refresh_credentials(client, force=True)
            self.assertEqual(offline_result.status, "network_error")


if __name__ == "__main__":
    unittest.main()

