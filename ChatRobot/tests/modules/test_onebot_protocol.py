"""Offline Phase 0 coverage for OneBot DTO and protocol contracts."""

from __future__ import annotations

import ast
import inspect
import unittest
from collections.abc import Mapping
from typing import Any

import tests  # noqa: F401
from integrations.napcat.gateway import NapCatQQGateway
from integrations.onebot_v11.client import OneBotClient
from integrations.onebot_v11.events import event_from_payload, message_from_payload
from integrations.onebot_v11.protocols import (
    ConnectionStateCallback,
    OneBotApiCallResult,
    OneBotApiCallStatus,
    OneBotApiResponse,
    OneBotEvent,
    OneBotMessage,
    OneBotSendOutcome,
    OneBotSendStatus,
    OneBotTransport,
    QQGateway,
    normalize_onebot_message_id,
)


class TestOneBotProtocol(unittest.TestCase):
    def test_message_id_normalization_is_local_and_strict(self) -> None:
        self.assertEqual(normalize_onebot_message_id(7), "7")
        self.assertEqual(normalize_onebot_message_id("  abc  "), "abc")
        self.assertIsNone(normalize_onebot_message_id("  "))
        with self.assertRaises(TypeError):
            normalize_onebot_message_id(True)

    def test_event_and_message_dtos_preserve_sender_display_fields(self) -> None:
        payload: Mapping[str, Any] = {
            "post_type": "message",
            "message_type": "group",
            "message_id": 19,
            "raw_message": "hello",
            "sender": {"nickname": "昵称", "card": "群名片"},
            "message": [{"type": "text", "data": {"text": "hello"}}],
        }
        event = event_from_payload(payload)
        self.assertIsInstance(event, OneBotEvent)
        self.assertEqual((event.post_type, event.event_type), ("message", "group"))
        message = message_from_payload(payload)
        self.assertIsInstance(message, OneBotMessage)
        self.assertEqual(message.message_id, "19")
        self.assertEqual(message.sender_nickname, "昵称")
        self.assertEqual(message.sender_card, "群名片")
        self.assertEqual(message.raw_message, "hello")
        self.assertEqual(message.message_segments[0]["type"], "text")

    def test_api_receipt_normalizes_echo_and_keeps_data_mapping(self) -> None:
        receipt = OneBotApiResponse.from_payload(
            {"status": "ok", "retcode": 0, "echo": 42, "data": {"message_id": 9}}
        )
        self.assertEqual(receipt.status, "ok")
        self.assertEqual(receipt.retcode, 0)
        self.assertEqual(receipt.echo, "42")
        self.assertEqual(receipt.data, {"message_id": 9})

    def test_public_protocols_have_no_core_dependency(self) -> None:
        for module_name in (
            "integrations.onebot_v11.protocols",
            "integrations.onebot_v11.events",
            "integrations.onebot_v11.client",
            "integrations.napcat.gateway",
        ):
            module = __import__(module_name, fromlist=["*"])
            tree = ast.parse(inspect.getsource(module))
            imported_names = {
                alias.name.split(".")[0]
                for node in ast.walk(tree)
                if isinstance(node, ast.Import)
                for alias in node.names
            }
            imported_names.update(
                alias.name.split(".")[0]
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.module
                for alias in node.names
            )
            self.assertNotIn("core", imported_names, module_name)
            self.assertNotIn("adapters", imported_names, module_name)

    def test_client_protocol_keeps_pending_future_and_timeout_parameters(self) -> None:
        call_api = inspect.signature(OneBotClient.call_api)
        self.assertEqual(tuple(call_api.parameters), ("self", "action", "params", "timeout"))
        self.assertEqual(call_api.parameters["timeout"].default, 15.0)
        self.assertEqual(
            tuple(inspect.signature(OneBotTransport.send).parameters), ("self", "payload")
        )
        self.assertIn("close", dir(OneBotClient))
        self.assertIn("close", dir(QQGateway))

    def test_napcat_gateway_exposes_reconnect_max_backoff_default(self) -> None:
        init_sig = inspect.signature(NapCatQQGateway.__init__)
        self.assertIn("reconnect_max_backoff_seconds", init_sig.parameters)
        param = init_sig.parameters["reconnect_max_backoff_seconds"]
        self.assertEqual(param.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertEqual(param.default, 15.0)

    def test_three_state_and_api_call_dtos_are_frozen_and_exported(self) -> None:
        self.assertEqual(
            [item.value for item in OneBotApiCallStatus],
            ["ok", "failed", "disconnected", "timeout"],
        )
        self.assertEqual(
            [item.value for item in OneBotSendStatus],
            ["sent", "failed", "unconfirmed"],
        )
        api_result = OneBotApiCallResult(status=OneBotApiCallStatus.OK, payload={"status": "ok"})
        self.assertEqual(api_result.reason, "")
        send_outcome = OneBotSendOutcome(status=OneBotSendStatus.UNCONFIRMED, reason="timeout")
        self.assertIsNone(send_outcome.message_id)
        self.assertIsNotNone(ConnectionStateCallback)
        with self.assertRaises(AttributeError):
            api_result.reason = "mutated"  # type: ignore[misc]
        with self.assertRaises(AttributeError):
            send_outcome.reason = "mutated"  # type: ignore[misc]

    def test_gateway_and_client_expose_three_state_and_callback_contracts(self) -> None:
        detailed_sig = inspect.signature(OneBotClient.call_api_detailed)
        self.assertEqual(tuple(detailed_sig.parameters), ("self", "action", "params", "timeout"))
        self.assertEqual(detailed_sig.parameters["timeout"].default, 15.0)

        init_sig = inspect.signature(NapCatQQGateway.__init__)
        self.assertIn("on_connection_change", init_sig.parameters)
        callback_param = init_sig.parameters["on_connection_change"]
        self.assertEqual(callback_param.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIsNone(callback_param.default)
        self.assertTrue(callable(NapCatQQGateway.set_connection_change_callback))
        self.assertTrue(callable(NapCatQQGateway.send_message_with_outcome))


if __name__ == "__main__":
    unittest.main()
