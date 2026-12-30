"""B 站凭证续期与适配层静默检查离线单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, cast

import httpx

import tests  # noqa: F401
from adapters.bilibili.adapter import BilibiliAdapter
from core.config import Settings
from integrations.bilibili import BiliAuthManager, BiliCredentials


class TestBiliCredentials(unittest.IsolatedAsyncioTestCase):
    async def test_missing_credentials_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth = BiliAuthManager(Path(td) / "credentials.json")
            result = await auth.refresh_credentials(httpx.AsyncClient(), force=True)
            self.assertEqual(result.reason_category, "missing_credentials")
            self.assertFalse(result.ok)

    async def test_refresh_success_saves_only_complete_result(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                200,
                json={"code": 0, "data": {"refresh_token": "new_refresh"}},
                headers={
                    "set-cookie": "SESSDATA=new_sess; Path=/, bili_jct=new_csrf; Path=/, DedeUserID=42; Path=/"
                },
            )

        with tempfile.TemporaryDirectory() as td:
            auth = BiliAuthManager(Path(td) / "credentials.json")
            auth.save_credentials(BiliCredentials("old_sess", "old_csrf", "42", "old_refresh"))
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
            del request
            return httpx.Response(200, json={"code": -101, "message": "denied"})

        def offline(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline", request=request)

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "credentials.json"
            auth = BiliAuthManager(path)
            auth.save_credentials(BiliCredentials("s", "c", "42", "refresh"))
            async with httpx.AsyncClient(transport=httpx.MockTransport(rejected)) as client:
                rejected_result = await auth.refresh_credentials(client, force=True)
            self.assertEqual(rejected_result.reason_category, "api_rejected:-101")
            async with httpx.AsyncClient(transport=httpx.MockTransport(offline)) as client:
                offline_result = await auth.refresh_credentials(client, force=True)
            self.assertEqual(offline_result.reason_category, "network_error")

    async def test_valid_cookie_without_refresh_token_returns_not_needed_when_not_forced(
        self,
    ) -> None:
        def not_needed_handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(200, json={"code": 0, "data": {"refresh": False}})

        def need_refresh_handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(200, json={"code": 0, "data": {"refresh": True}})

        with tempfile.TemporaryDirectory() as td:
            auth = BiliAuthManager(Path(td) / "credentials.json")
            auth.save_credentials(BiliCredentials("valid_sess", "valid_csrf", "42", ""))

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(not_needed_handler)
            ) as client:
                res_ok = await auth.refresh_credentials(client, force=False)
            self.assertTrue(res_ok.ok)
            self.assertEqual(res_ok.reason_category, "not_needed")

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(need_refresh_handler)
            ) as client:
                res_missing = await auth.refresh_credentials(client, force=False)
            self.assertFalse(res_missing.ok)
            self.assertEqual(res_missing.reason_category, "missing_refresh_token")

    async def test_adapter_refresh_credentials_if_needed_is_silent_when_not_needed(self) -> None:
        def not_needed_handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(200, json={"code": 0, "data": {"refresh": False}})

        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            cred_path = Path(td) / "credentials.json"
            env_path.write_text(f"BILI_CREDENTIALS_PATH={cred_path}\n", encoding="utf-8")
            auth = BiliAuthManager(cred_path)
            auth.save_credentials(BiliCredentials("valid_sess", "valid_csrf", "42", ""))
            alerts: list[str] = []

            class _Brain:
                def register_adapter(self, adapter: object) -> None:
                    del adapter
                    return None

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(not_needed_handler)
            ) as http_client:
                adapter = BilibiliAdapter(
                    Settings(env_path=env_path),
                    cast(Any, _Brain()),
                    auth=auth,
                    http_client=http_client,
                    on_risk_alert=alerts.append,
                )
                result = await adapter.refresh_credentials_if_needed(force=False)
            self.assertTrue(result.ok)
            self.assertEqual(result.reason_category, "not_needed")
            self.assertEqual(alerts, [])


if __name__ == "__main__":
    unittest.main()
