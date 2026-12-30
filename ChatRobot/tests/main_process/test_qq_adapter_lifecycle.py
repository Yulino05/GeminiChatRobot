from __future__ import annotations

import asyncio
import inspect
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any

import main
from adapters.qq import build_qq_adapter
from adapters.qq.adapter import QQAdapter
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

    def test_main_uses_factory_and_public_lifecycle_only(self) -> None:
        source = inspect.getsource(main)
        self.assertIn("build_qq_adapter", source)
        self.assertNotIn("NapCatAdapter", source)
        self.assertNotIn("._stop_event", source)

    def test_default_factory_builds_modular_qq_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Settings(env_path=Path(td) / ".env")
            brain = _Brain()
            adapter = build_qq_adapter(cfg, brain)
            self.assertIsInstance(adapter, QQAdapter)
            self.assertEqual(brain.adapters, [adapter])

    def test_legacy_napcat_imports_are_completely_removed_from_production(self) -> None:
        root = Path(__file__).resolve().parents[2]
        pattern = re.compile(
            r"^\s*(?:from|import)\s+adapters\.napcat(?:_legacy|_parser)?(?:\s|\.|$)"
        )
        violations: list[str] = []
        for path in (root / "src").rglob("*.py"):
            relative = path.relative_to(root)
            if "__pycache__" in relative.parts:
                continue
            for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    violations.append(f"{relative}:{line_number}")
        self.assertEqual(violations, [])


if __name__ == "__main__":
    unittest.main()
