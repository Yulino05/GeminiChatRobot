from __future__ import annotations

import asyncio
import base64
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.qq.adapter import QQAdapter
from adapters.qq.factory import build_qq_adapter
from core.config import Settings
from core.identifiers import make_user_id
from core.protocol import (
    AdapterHostPort,
    AdapterRegistryPort,
    ChannelAdapter,
    IncomingMessage,
    MessageIngressPort,
)
from integrations.onebot_v11.protocols import OneBotEvent, OneBotMessage


class _Brain:
    def __init__(self) -> None:
        self.adapters: list[Any] = []
        self.events: list[Any] = []
        self.changelog = _Changelog()

    def register_adapter(self, adapter: Any) -> None:
        self.adapters.append(adapter)

    async def handle_incoming(self, message: Any, adapter: Any) -> None:
        self.events.append((message, adapter))


class _Changelog:
    def get_current_version_label(self) -> str:
        return "test-version"


class _Gateway:
    def __init__(self) -> None:
        self.is_stopped = False
        self.connected = False
        self.sent: list[dict[str, Any]] = []
        self.fetched: list[str] = []
        self.events: list[OneBotEvent] = []
        self.closed = 0

    async def wait_until_connected(self, timeout: float = 15.0) -> bool:
        del timeout
        return self.connected and not self.is_stopped

    async def stop_accepting(self) -> None:
        self.is_stopped = True

    async def run_forever(self, on_event: Any, *, stop_event: asyncio.Event) -> None:
        for event in self.events:
            if stop_event.is_set():
                return
            await on_event(event)
        await stop_event.wait()

    async def send_message(
        self,
        *,
        target_id: str,
        message: list[dict[str, Any]],
        is_private: bool,
        reply_message_id: str | None = None,
    ) -> str:
        self.sent.append(
            {
                "target_id": target_id,
                "message": message,
                "is_private": is_private,
                "reply_message_id": reply_message_id,
            }
        )
        return "9001"

    async def fetch_message(self, message_id: str) -> OneBotMessage | None:
        self.fetched.append(message_id)
        return OneBotMessage(
            message_id=message_id,
            message_segments=({"type": "text", "data": {"text": "被引用的内容"}},),
            sender_nickname="昵称",
            sender_card="群名片",
        )

    async def close(self) -> None:
        self.closed += 1


def _settings() -> Settings:
    return Settings(env_path=Path(".env.phase2-test-missing"))


class TestQQAdapter(unittest.IsolatedAsyncioTestCase):
    async def test_group_event_conversion_and_immediate_registration(self) -> None:
        brain = _Brain()
        gateway = _Gateway()
        adapter = QQAdapter(_settings(), brain, gateway)
        self.assertEqual(brain.adapters, [adapter])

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
                    "message_id": 501,
                    "sender": {"card": "群昵称", "nickname": "原昵称"},
                    "message": [
                        {"type": "at", "data": {"qq": "20002", "name": "小明"}},
                        {"type": "text", "data": {"text": "你好"}},
                    ],
                },
            )
        )
        await asyncio.sleep(0)
        self.assertEqual(len(brain.events), 1)
        message = brain.events[0][0]
        self.assertEqual(message.session_id, "qq:group:100001")
        self.assertEqual(message.user_id, "qq:user:20001")
        self.assertEqual(message.at_user_ids, ["qq:user:20002"])
        self.assertEqual(message.text, "你好")
        self.assertFalse(message.is_at_bot)

    async def test_private_event_conversion_and_meta_log_path(self) -> None:
        brain = _Brain()
        adapter = QQAdapter(_settings(), brain, _Gateway())
        await adapter._handle_event(
            OneBotEvent(
                post_type="meta_event",
                event_type="lifecycle",
                payload={
                    "post_type": "meta_event",
                    "meta_event_type": "lifecycle",
                    "sub_type": "connect",
                    "self_id": 99999,
                },
            )
        )
        await adapter._handle_event(
            OneBotEvent(
                post_type="message",
                event_type="private",
                payload={
                    "post_type": "message",
                    "message_type": "private",
                    "user_id": 20001,
                    "self_id": 99999,
                    "message_id": "601",
                    "sender": {"remark": "主人", "nickname": "昵称"},
                    "message": [{"type": "text", "data": {"text": "私聊"}}],
                },
            )
        )
        await asyncio.sleep(0)
        message = brain.events[0][0]
        self.assertEqual(message.session_id, "qq:dm:20001")
        self.assertTrue(message.is_private)
        self.assertTrue(message.is_at_bot)

    async def test_text_image_and_quoted_message_assembly(self) -> None:
        brain = _Brain()
        gateway = _Gateway()
        adapter = QQAdapter(_settings(), brain, gateway)
        result = await adapter.send_text(
            target_id="qq:group:100001",
            text="回复",
            is_private=False,
            reply_message_id=123,
        )
        self.assertEqual(result, "9001")
        self.assertEqual(gateway.sent[0]["target_id"], "100001")
        self.assertEqual(gateway.sent[0]["reply_message_id"], "123")
        self.assertEqual(gateway.sent[0]["message"][0]["type"], "text")

        with tempfile.TemporaryDirectory() as td:
            image = Path(td) / "sticker.bin"
            image.write_bytes(b"phase2-image")
            image_result = await adapter.send_image(
                target_id="qq:group:100001",
                image_path=image,
                is_private=False,
                at_user_ids=[make_user_id("qq", 20002)],
            )
        self.assertEqual(image_result, "9001")
        image_segments = gateway.sent[1]["message"]
        self.assertEqual(image_segments[0], {"type": "at", "data": {"qq": "20002"}})
        self.assertTrue(image_segments[-1]["data"]["file"].startswith("base64://"))
        encoded = image_segments[-1]["data"]["file"].removeprefix("base64://")
        self.assertEqual(base64.b64decode(encoded), b"phase2-image")

        quoted, images = await adapter.fetch_quoted_message(
            session_id="qq:group:100001",
            reply_message_id=777,
            self_id="qq:user:99999",
        )
        self.assertEqual(quoted, "群名片: 被引用的内容")
        self.assertEqual(images, [])
        self.assertEqual(gateway.fetched, ["777"])

    async def test_lifecycle_and_capabilities_are_public(self) -> None:
        gateway = _Gateway()
        adapter = QQAdapter(_settings(), _Brain(), gateway)
        gateway.connected = True
        self.assertTrue(await adapter.wait_until_connected())
        self.assertTrue(adapter.capabilities.supports_proactive)
        self.assertFalse(adapter.capabilities.is_public_channel)
        await adapter.stop_accepting()
        await adapter.stop_accepting()
        self.assertTrue(adapter.is_stopped)
        await adapter.close()
        await adapter.close()
        self.assertEqual(gateway.closed, 1)

    def test_factory_defaults_to_modular_and_rejects_removed_impl(self) -> None:
        brain: Any = _Brain()
        cfg = _settings()
        default_adapter = build_qq_adapter(cfg, brain)
        self.assertIsInstance(default_adapter, QQAdapter)
        modular = build_qq_adapter(cfg, brain, impl="modular")
        self.assertIsInstance(modular, QQAdapter)
        with self.assertRaises(ValueError):
            build_qq_adapter(cfg, brain, impl="legacy")  # type: ignore[arg-type]

    async def test_minimal_adapter_host_port_with_explicit_version_label_getter(self) -> None:
        class _MinimalHost:
            __slots__ = ("adapters", "events")

            def __init__(self) -> None:
                self.adapters: list[ChannelAdapter] = []
                self.events: list[tuple[IncomingMessage, ChannelAdapter]] = []

            def register_adapter(self, adapter: ChannelAdapter) -> None:
                self.adapters.append(adapter)

            async def handle_incoming(self, msg: IncomingMessage, adapter: ChannelAdapter) -> None:
                self.events.append((msg, adapter))

        host = _MinimalHost()
        self.assertIsInstance(host, AdapterRegistryPort)
        self.assertIsInstance(host, MessageIngressPort)
        self.assertIsInstance(host, AdapterHostPort)
        self.assertFalse(hasattr(host, "changelog"))
        self.assertFalse(hasattr(host, "memory"))
        self.assertFalse(hasattr(host, "state_engine"))

        gateway = _Gateway()
        adapter = QQAdapter(
            _settings(),
            host,
            gateway,
            version_label_getter=lambda: "v0.7.2-narrow-test",
        )
        self.assertEqual(host.adapters, [adapter])

        with self.assertLogs("jiqimao.adapter.qq", level="INFO") as logs:
            await adapter._handle_event(
                OneBotEvent(
                    post_type="meta_event",
                    event_type="lifecycle",
                    payload={
                        "post_type": "meta_event",
                        "meta_event_type": "lifecycle",
                        "sub_type": "connect",
                        "self_id": 99999,
                    },
                )
            )
        self.assertTrue(any("v0.7.2-narrow-test" in line for line in logs.output))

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
                    "message_id": 701,
                    "sender": {"nickname": "测试群友"},
                    "message": [{"type": "text", "data": {"text": "窄接口测试"}}],
                },
            )
        )
        await asyncio.sleep(0)
        self.assertEqual(len(host.events), 1)
        self.assertEqual(host.events[0][0].session_id, "qq:group:100001")
        self.assertIs(host.events[0][1], adapter)

        # 未注入 version_label_getter 且宿主无 changelog 属性时也不抛异常
        fallback_adapter = QQAdapter(_settings(), host, _Gateway())
        with self.assertLogs("jiqimao.adapter.qq", level="INFO") as fallback_logs:
            await fallback_adapter._handle_event(
                OneBotEvent(
                    post_type="meta_event",
                    event_type="lifecycle",
                    payload={
                        "post_type": "meta_event",
                        "meta_event_type": "lifecycle",
                        "sub_type": "connect",
                        "self_id": 99999,
                    },
                )
            )
        self.assertTrue(any("unknown" in line for line in fallback_logs.output))

        # 工厂同样支持最小 AdapterHostPort 与显式 version_label_getter 及重连退避透传
        factory_host = _MinimalHost()
        custom_cfg = _settings()
        custom_cfg.napcat_reconnect_max_backoff_seconds = 12.0
        built = build_qq_adapter(
            custom_cfg,
            factory_host,
            version_label_getter=lambda: "v0.7.2-factory-label",
        )
        self.assertIsInstance(built, QQAdapter)
        self.assertEqual(factory_host.adapters, [built])
        assert isinstance(built, QQAdapter)
        self.assertEqual(built._get_version_label(), "v0.7.2-factory-label")
        self.assertEqual(built.gateway.reconnect_max_backoff_seconds, 12.0)
