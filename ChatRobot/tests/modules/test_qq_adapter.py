from __future__ import annotations

import asyncio
import base64
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.qq.adapter import QQAdapter
from adapters.qq.factory import build_qq_adapter
from core.config import Settings
from core.identifiers import make_user_id
from core.lifecycle_wake import LifecycleRuntimeState
from core.protocol import (
    AdapterHostPort,
    AdapterRegistryPort,
    ChannelAdapter,
    IncomingMessage,
    MessageIngressPort,
    SendOutcome,
    SendStatus,
)
from integrations.napcat.gateway import NapCatQQGateway
from integrations.onebot_v11.protocols import (
    OneBotEvent,
    OneBotMessage,
    OneBotMessageId,
    OneBotMessageIdInput,
    OneBotSendOutcome,
    OneBotSendStatus,
)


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
        message: Sequence[Mapping[str, Any]],
        is_private: bool,
        reply_message_id: OneBotMessageIdInput = None,
    ) -> OneBotMessageId | None:
        self.sent.append(
            {
                "target_id": target_id,
                "message": list(message),
                "is_private": is_private,
                "reply_message_id": reply_message_id,
            }
        )
        return "9001"

    async def fetch_message(
        self,
        message_id: OneBotMessageIdInput,
    ) -> OneBotMessage | None:
        normalized = str(message_id) if message_id is not None else ""
        self.fetched.append(normalized)
        return OneBotMessage(
            message_id=normalized,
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
        self.assertIsInstance(built.gateway, NapCatQQGateway)
        assert isinstance(built.gateway, NapCatQQGateway)
        self.assertEqual(built.gateway.reconnect_max_backoff_seconds, 12.0)

    async def test_send_text_and_image_with_outcome_maps_three_states_and_legacy_fallback(
        self,
    ) -> None:
        class _ThreeStateGateway(_Gateway):
            def __init__(self) -> None:
                super().__init__()
                self.outcomes: list[OneBotSendOutcome] = []

            async def send_message_with_outcome(
                self,
                *,
                target_id: str,
                message: Sequence[Mapping[str, Any]],
                is_private: bool,
                reply_message_id: OneBotMessageIdInput = None,
            ) -> OneBotSendOutcome:
                self.sent.append(
                    {
                        "target_id": target_id,
                        "message": list(message),
                        "is_private": is_private,
                        "reply_message_id": reply_message_id,
                    }
                )
                return self.outcomes.pop(0)

        gateway = _ThreeStateGateway()
        gateway.outcomes = [
            OneBotSendOutcome(status=OneBotSendStatus.SENT, message_id="9001"),
            OneBotSendOutcome(status=OneBotSendStatus.SENT, message_id=None),
            OneBotSendOutcome(
                status=OneBotSendStatus.FAILED,
                message_id=None,
                reason="status='failed',retcode=1400",
            ),
            OneBotSendOutcome(
                status=OneBotSendStatus.UNCONFIRMED,
                message_id=None,
                reason="timeout",
            ),
            OneBotSendOutcome(status=OneBotSendStatus.SENT, message_id=None),
            OneBotSendOutcome(
                status=OneBotSendStatus.UNCONFIRMED,
                message_id=None,
                reason="timeout",
            ),
            OneBotSendOutcome(status=OneBotSendStatus.SENT, message_id="9002"),
            OneBotSendOutcome(status=OneBotSendStatus.UNCONFIRMED, reason="timeout"),
        ]
        adapter = QQAdapter(_settings(), _Brain(), gateway)

        self.assertEqual(
            await adapter.send_text_with_outcome(
                target_id="qq:dm:20001", text="hi", is_private=True
            ),
            SendOutcome(status=SendStatus.SENT, message_id="9001", reason=""),
        )
        self.assertEqual(
            await adapter.send_text_with_outcome(
                target_id="qq:dm:20001", text="ok-no-id", is_private=True
            ),
            SendOutcome(status=SendStatus.SENT, message_id=None, reason=""),
        )
        self.assertEqual(
            await adapter.send_text_with_outcome(
                target_id="qq:dm:20001", text="fail", is_private=True
            ),
            SendOutcome(
                status=SendStatus.FAILED,
                message_id=None,
                reason="status='failed',retcode=1400",
            ),
        )
        self.assertEqual(
            await adapter.send_text_with_outcome(
                target_id="qq:dm:20001", text="timeout", is_private=True
            ),
            SendOutcome(status=SendStatus.UNCONFIRMED, message_id=None, reason="timeout"),
        )

        with tempfile.TemporaryDirectory() as td:
            image = Path(td) / "img.bin"
            image.write_bytes(b"img-bytes")
            self.assertEqual(
                await adapter.send_image_with_outcome(
                    target_id="qq:group:100001",
                    image_path=image,
                    is_private=False,
                ),
                SendOutcome(status=SendStatus.SENT, message_id=None, reason=""),
            )
            self.assertEqual(
                await adapter.send_image_with_outcome(
                    target_id="qq:group:100001",
                    image_path=image,
                    is_private=False,
                ),
                SendOutcome(status=SendStatus.UNCONFIRMED, message_id=None, reason="timeout"),
            )
            missing_outcome = await adapter.send_image_with_outcome(
                target_id="qq:group:100001",
                image_path=Path(td) / "does-not-exist.bin",
                is_private=False,
            )
            self.assertEqual(missing_outcome.status, SendStatus.FAILED)
            self.assertIsNone(missing_outcome.message_id)

        # Legacy send_text stays backward-compatible
        self.assertEqual(
            await adapter.send_text(target_id="qq:dm:20001", text="legacy-ok", is_private=True),
            "9002",
        )
        self.assertIsNone(
            await adapter.send_text(
                target_id="qq:dm:20001", text="legacy-unconfirmed", is_private=True
            )
        )

        # Fallback for legacy gateways without send_message_with_outcome
        class _NoneLegacyGateway(_Gateway):
            async def send_message(
                self,
                *,
                target_id: str,
                message: Sequence[Mapping[str, Any]],
                is_private: bool,
                reply_message_id: OneBotMessageIdInput = None,
            ) -> OneBotMessageId | None:
                del target_id, message, is_private, reply_message_id
                return None

        legacy_ok = QQAdapter(_settings(), _Brain(), _Gateway())
        self.assertEqual(
            await legacy_ok.send_text_with_outcome(
                target_id="qq:group:100001", text="legacy", is_private=False
            ),
            SendOutcome(status=SendStatus.SENT, message_id="9001", reason=""),
        )
        legacy_none = QQAdapter(_settings(), _Brain(), _NoneLegacyGateway())
        self.assertEqual(
            await legacy_none.send_text_with_outcome(
                target_id="qq:group:100001", text="legacy-none", is_private=False
            ),
            SendOutcome(
                status=SendStatus.FAILED,
                message_id=None,
                reason="gateway_send_returned_none",
            ),
        )

    async def test_connection_change_callback_through_adapter_and_factory(self) -> None:
        class _CallbackGateway(_Gateway):
            def __init__(self) -> None:
                super().__init__()
                self.cb: Any = None

            def set_connection_change_callback(self, callback: Any) -> None:
                self.cb = callback

        events: list[tuple[str, bool]] = []
        gateway = _CallbackGateway()
        adapter = QQAdapter(
            _settings(),
            _Brain(),
            gateway,
            on_connection_change=lambda platform, connected: events.append((platform, connected)),
        )
        self.assertIsNotNone(gateway.cb)
        gateway.cb(True)
        # Meta lifecycle connect after gateway connect is deduplicated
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
        gateway.cb(False)
        gateway.cb(True)
        await adapter.close()
        await adapter.close()
        self.assertEqual(
            events,
            [("qq", True), ("qq", False), ("qq", True), ("qq", False)],
        )

        # Legacy gateway without set_connection_change_callback still fires via meta_event & close
        legacy_events: list[tuple[str, bool]] = []
        legacy_adapter = QQAdapter(
            _settings(),
            _Brain(),
            _Gateway(),
            on_connection_change=lambda p, c: legacy_events.append((p, c)),
        )
        await legacy_adapter._handle_event(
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
        await legacy_adapter.close()
        self.assertEqual(legacy_events, [("qq", True), ("qq", False)])

        # Exception inside callback is isolated and logged
        def _broken_cb(platform: str, connected: bool) -> None:
            del platform, connected
            raise RuntimeError("callback boom")

        broken_gw = _CallbackGateway()
        QQAdapter(_settings(), _Brain(), broken_gw, on_connection_change=_broken_cb)
        with self.assertLogs("jiqimao.adapter.qq", level="WARNING") as captured:
            broken_gw.cb(True)
        self.assertTrue(any("QQ 连接状态回调异常" in line for line in captured.output))

        # Factory forwards on_connection_change into NapCatQQGateway without expanding AdapterHostPort
        lifecycle = LifecycleRuntimeState()
        lifecycle.mark_local_ready()
        factory_events: list[tuple[str, bool]] = []

        def _on_conn(platform: str, connected: bool) -> None:
            factory_events.append((platform, connected))
            lifecycle.on_platform_connection_change(platform, connected, now_mono=100.0)

        built = build_qq_adapter(
            _settings(),
            _Brain(),
            on_connection_change=_on_conn,
        )
        self.assertIsInstance(built, QQAdapter)
        assert isinstance(built, QQAdapter)
        self.assertIsInstance(built.gateway, NapCatQQGateway)
        assert isinstance(built.gateway, NapCatQQGateway)
        built.gateway._set_connected_state(True)
        self.assertEqual(factory_events, [("qq", True)])
        self.assertFalse(lifecycle.is_platform_ready("qq", now_mono=119.0))
        self.assertTrue(lifecycle.is_platform_ready("qq", now_mono=120.0))
        await built.close()
        self.assertEqual(factory_events, [("qq", True), ("qq", False)])
        self.assertFalse(lifecycle.is_platform_ready("qq", now_mono=125.0))
