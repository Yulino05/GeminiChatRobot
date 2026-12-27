from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from typing import Any

from adapters.qq.adapter import QQAdapter
from adapters.qq.factory import rollback_qq_adapter
from core.config import Settings
from integrations.onebot_v11.protocols import OneBotEvent


class _Brain:
    def __init__(self) -> None:
        self.adapters: list[Any] = []
        self.messages: list[Any] = []
        self.changelog = _Changelog()

    def register_adapter(self, adapter: Any) -> None:
        self.adapters.append(adapter)

    async def handle_incoming(self, message: Any, adapter: Any) -> None:
        self.messages.append((message, adapter))


class _Changelog:
    def get_current_version_label(self) -> str:
        return "test-version"


class _Gateway:
    def __init__(self) -> None:
        self.is_stopped = False
        self.handler: Any = None
        self.stop_calls = 0
        self.close_calls = 0

    async def wait_until_connected(self, timeout: float = 15.0) -> bool:
        del timeout
        return not self.is_stopped

    async def stop_accepting(self) -> None:
        self.stop_calls += 1
        self.is_stopped = True

    async def run_forever(self, on_event: Any, *, stop_event: asyncio.Event) -> None:
        self.handler = on_event
        await stop_event.wait()

    async def send_message(self, **kwargs: Any) -> str:
        del kwargs
        return "1"

    async def fetch_message(self, message_id: str) -> None:
        del message_id
        return None

    async def close(self) -> None:
        self.close_calls += 1


class _Factory:
    def __init__(self, replacement: Any) -> None:
        self.replacement = replacement
        self.calls: list[str] = []

    def build(self, cfg: Any, brain: Any, *, impl: str) -> Any:
        del cfg, brain
        self.calls.append(impl)
        return self.replacement


class _FailingLegacyFactory(_Factory):
    def build(self, cfg: Any, brain: Any, *, impl: str) -> Any:
        self.calls.append(impl)
        if impl == "legacy":
            raise RuntimeError("legacy construction failed")
        del cfg, brain
        return self.replacement


def _settings() -> Settings:
    return Settings(env_path=Path(".env.phase2-lifecycle-missing"))


class TestQQAdapterLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_run_forever_uses_gateway_callback_and_close_is_idempotent(self) -> None:
        gateway = _Gateway()
        adapter = QQAdapter(_settings(), _Brain(), gateway)
        running = asyncio.create_task(adapter.run_forever())
        for _ in range(10):
            if gateway.handler is not None:
                break
            await asyncio.sleep(0)
        self.assertIsNotNone(gateway.handler)
        await adapter.stop_accepting()
        await running
        await adapter.close()
        await adapter.close()
        self.assertEqual(gateway.close_calls, 1)

    async def test_rollback_closes_current_before_building_legacy(self) -> None:
        gateway = _Gateway()
        current = QQAdapter(_settings(), _Brain(), gateway)
        replacement = object()
        factory = _Factory(replacement)
        result = await rollback_qq_adapter(current, factory, _settings(), _Brain())
        self.assertIs(result, replacement)
        self.assertEqual(factory.calls, ["legacy"])
        self.assertEqual(gateway.close_calls, 1)
        self.assertTrue(current.is_stopped)

    async def test_modular_event_callback_remains_off_core_gateway_internals(self) -> None:
        brain = _Brain()
        gateway = _Gateway()
        adapter = QQAdapter(_settings(), brain, gateway)
        await adapter._handle_event(
            OneBotEvent(
                post_type="message",
                event_type="group",
                payload={
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 100001,
                    "user_id": 20001,
                    "self_id": 99999,
                    "message_id": "1",
                    "sender": {"nickname": "测试"},
                    "message": [{"type": "text", "data": {"text": "hello"}}],
                },
            )
        )
        await asyncio.sleep(0)
        self.assertEqual(brain.messages[0][0].session_id, "qq:group:100001")

    async def test_rollback_rebuilds_modular_if_legacy_creation_fails(self) -> None:
        gateway = _Gateway()
        current = QQAdapter(_settings(), _Brain(), gateway)
        replacement = object()
        factory = _FailingLegacyFactory(replacement)
        result = await rollback_qq_adapter(current, factory, _settings(), _Brain())
        self.assertIs(result, replacement)
        self.assertEqual(factory.calls, ["legacy", "modular"])
