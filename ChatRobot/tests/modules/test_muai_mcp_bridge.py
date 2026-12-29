from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tools.muai_ipc_client import (
    IpcError,
    IpcErrorCode,
    IpcResponse,
    MuaiIpcClient,
)
from tools.muai_mcp_bridge import (
    DEFAULT_PROTOCOL_VERSION,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    SERVER_INFO,
    MuaiMcpBridge,
    main,
)


class _StubIpcClient(MuaiIpcClient):
    """离线测试用 Stub 客户端，记录调用并返回预设 IpcResponse。"""

    def __init__(self, responses: dict[str, IpcResponse | Exception] | None = None) -> None:
        super().__init__(discovery_path=Path("unused_discovery.json"), timeout_seconds=1.0)
        self._responses: dict[str, IpcResponse | Exception] = responses or {}
        self.calls: list[tuple[str, Any]] = []

    def _dispatch(self, name: str, arg: Any = None) -> IpcResponse:
        self.calls.append((name, arg))
        configured = self._responses.get(name)
        if isinstance(configured, Exception):
            raise configured
        if isinstance(configured, IpcResponse):
            return configured
        return IpcResponse(
            ok=True,
            method=name,
            request_id=f"req-{name}",
            result={"called": name, "arg": arg},
        )

    def status(self) -> IpcResponse:
        return self._dispatch("status")

    def start(self) -> IpcResponse:
        return self._dispatch("start")

    def stop(self) -> IpcResponse:
        return self._dispatch("stop")

    def restart(self) -> IpcResponse:
        return self._dispatch("restart")

    def logs(self) -> IpcResponse:
        return self._dispatch("logs")

    def config_get(self) -> IpcResponse:
        return self._dispatch("config_get")

    def config_update(self, values: dict[str, Any]) -> IpcResponse:
        return self._dispatch("config_update", values)

    def health_check(self) -> IpcResponse:
        return self._dispatch("health_check")


class TestMuaiMcpBridge(unittest.TestCase):
    def test_initialize_and_notifications_initialized_and_ping(self) -> None:
        bridge = MuaiMcpBridge(_StubIpcClient())

        init_resp = bridge.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            }
        )
        self.assertIsNotNone(init_resp)
        assert init_resp is not None
        self.assertEqual(init_resp["jsonrpc"], "2.0")
        self.assertEqual(init_resp["id"], 1)
        self.assertEqual(
            init_resp["result"],
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        )

        fallback_init = bridge.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {"protocolVersion": "1999-01-01"},
            }
        )
        assert fallback_init is not None
        self.assertEqual(fallback_init["result"]["protocolVersion"], DEFAULT_PROTOCOL_VERSION)

        self.assertFalse(bridge.initialized)
        notif_resp = bridge.handle_message(
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
        )
        self.assertIsNone(notif_resp)
        self.assertTrue(bridge.initialized)

        ping_resp = bridge.handle_message({"jsonrpc": "2.0", "id": "p1", "method": "ping"})
        self.assertEqual(ping_resp, {"jsonrpc": "2.0", "id": "p1", "result": {}})

    def test_tools_list_exposes_all_eight_tools_with_schemas(self) -> None:
        bridge = MuaiMcpBridge(_StubIpcClient())
        resp = bridge.handle_message({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
        assert resp is not None
        tools = resp["result"]["tools"]
        names = [tool["name"] for tool in tools]
        self.assertEqual(
            names,
            [
                "muai_status",
                "muai_start",
                "muai_stop",
                "muai_restart",
                "muai_logs",
                "muai_config_get",
                "muai_config_update",
                "muai_health_check",
            ],
        )

        by_name = {tool["name"]: tool for tool in tools}
        for name, tool in by_name.items():
            self.assertIsInstance(tool["description"], str)
            self.assertTrue(tool["description"].strip())
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertFalse(schema["additionalProperties"])
            if name == "muai_config_update":
                self.assertEqual(schema["required"], ["values"])
                self.assertEqual(schema["properties"]["values"]["type"], "object")
            else:
                self.assertEqual(schema["properties"], {})

        # 验证返回副本不会污染模块级定义
        by_name["muai_status"]["description"] = "mutated"
        resp_again = bridge.handle_message({"jsonrpc": "2.0", "id": 11, "method": "tools/list"})
        assert resp_again is not None
        self.assertNotEqual(resp_again["result"]["tools"][0]["description"], "mutated")

    def test_all_eight_tools_call_dispatch(self) -> None:
        client = _StubIpcClient()
        bridge = MuaiMcpBridge(client)

        cases: list[tuple[str, dict[str, Any], str, Any]] = [
            ("muai_status", {}, "status", None),
            ("muai_start", {}, "start", None),
            ("muai_stop", {}, "stop", None),
            ("muai_restart", {}, "restart", None),
            ("muai_logs", {}, "logs", None),
            ("muai_config_get", {}, "config_get", None),
            (
                "muai_config_update",
                {"values": {"LOG_LEVEL": "INFO"}},
                "config_update",
                {"LOG_LEVEL": "INFO"},
            ),
            ("muai_health_check", {}, "health_check", None),
        ]

        for idx, (tool_name, arguments, expected_call, expected_arg) in enumerate(cases, start=1):
            resp = bridge.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                }
            )
            assert resp is not None
            result = resp["result"]
            self.assertFalse(result["isError"])
            structured = result["structuredContent"]
            self.assertTrue(structured["ok"])
            self.assertEqual(structured["result"], {"called": expected_call, "arg": expected_arg})
            self.assertEqual(len(result["content"]), 1)
            self.assertEqual(result["content"][0]["type"], "text")
            self.assertEqual(json.loads(result["content"][0]["text"]), structured)

        self.assertEqual(
            client.calls,
            [(expected_call, expected_arg) for _, _, expected_call, expected_arg in cases],
        )

    def test_ipc_error_codes_map_to_mcp_is_error_without_crashing(self) -> None:
        error_codes = [
            IpcErrorCode.DISCOVERY_MISSING,
            IpcErrorCode.DISCOVERY_INVALID,
            IpcErrorCode.DISCOVERY_STALE,
            IpcErrorCode.TIMEOUT,
            IpcErrorCode.UNAUTHORIZED,
            IpcErrorCode.INVALID_CONFIG,
            IpcErrorCode.SUPERVISOR_ERROR,
            IpcErrorCode.CHILD_CRASHED,
        ]
        for code in error_codes:
            client = _StubIpcClient(
                responses={
                    "status": IpcResponse(
                        ok=False,
                        method="status",
                        request_id="req-err",
                        error=IpcError(
                            code=code,
                            message=f"simulated {code.value} (<redacted>)",
                            http_status=503 if code == IpcErrorCode.SUPERVISOR_ERROR else None,
                        ),
                    )
                }
            )
            bridge = MuaiMcpBridge(client)
            resp = bridge.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": code.value,
                    "method": "tools/call",
                    "params": {"name": "muai_status"},
                }
            )
            assert resp is not None
            self.assertIn("result", resp)
            result = resp["result"]
            self.assertTrue(result["isError"])
            structured = result["structuredContent"]
            self.assertFalse(structured["ok"])
            self.assertEqual(structured["error"]["code"], code.value)
            self.assertIn("<redacted>", structured["error"]["message"])
            self.assertEqual(json.loads(result["content"][0]["text"]), structured)

    def test_real_ipc_client_missing_discovery_returns_structured_is_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            missing_path = Path(tmp_dir) / "runtime" / "supervisor_ipc.json"
            bridge = MuaiMcpBridge(MuaiIpcClient(discovery_path=missing_path, timeout_seconds=0.5))
            resp = bridge.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": "real-missing",
                    "method": "tools/call",
                    "params": {"name": "muai_status"},
                }
            )
            assert resp is not None
            result = resp["result"]
            self.assertTrue(result["isError"])
            self.assertEqual(result["structuredContent"]["ok"], False)
            self.assertEqual(
                result["structuredContent"]["error"]["code"],
                IpcErrorCode.DISCOVERY_MISSING.value,
            )

    def test_unexpected_client_exception_is_contained_as_is_error(self) -> None:
        fake_secret = "super-secret-bearer-token-xyz"
        client = _StubIpcClient(
            responses={"status": RuntimeError(f"unexpected boom with Bearer {fake_secret}")}
        )
        bridge = MuaiMcpBridge(client)
        resp = bridge.handle_message(
            {
                "jsonrpc": "2.0",
                "id": "exc-1",
                "method": "tools/call",
                "params": {"name": "muai_status"},
            }
        )
        assert resp is not None
        result = resp["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(
            result["structuredContent"]["error"]["code"],
            IpcErrorCode.SUPERVISOR_ERROR.value,
        )
        self.assertEqual(
            result["structuredContent"]["error"]["message"],
            "Bridge failed to invoke Supervisor IPC: RuntimeError",
        )
        self.assertNotIn(fake_secret, result["structuredContent"]["error"]["message"])
        self.assertNotIn(fake_secret, result["content"][0]["text"])

    def test_invalid_requests_unknown_method_unknown_tool_and_invalid_args(self) -> None:
        bridge = MuaiMcpBridge(_StubIpcClient())

        non_obj = bridge.handle_message(["not", "an", "object"])
        assert non_obj is not None
        self.assertEqual(non_obj["error"]["code"], INVALID_REQUEST)

        bad_ver = bridge.handle_message({"jsonrpc": "1.0", "id": 1, "method": "ping"})
        assert bad_ver is not None
        self.assertEqual(bad_ver["error"]["code"], INVALID_REQUEST)

        bad_id = bridge.handle_message({"jsonrpc": "2.0", "id": True, "method": "ping"})
        assert bad_id is not None
        self.assertEqual(bad_id["error"]["code"], INVALID_REQUEST)

        unknown_method = bridge.handle_message({"jsonrpc": "2.0", "id": 2, "method": "foo/bar"})
        assert unknown_method is not None
        self.assertEqual(unknown_method["error"]["code"], METHOD_NOT_FOUND)

        unknown_tool = bridge.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "muai_nonexistent", "arguments": {}},
            }
        )
        assert unknown_tool is not None
        self.assertEqual(unknown_tool["error"]["code"], INVALID_PARAMS)

        extra_no_arg = bridge.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "muai_status", "arguments": {"unexpected": 1}},
            }
        )
        assert extra_no_arg is not None
        self.assertEqual(extra_no_arg["error"]["code"], INVALID_PARAMS)

        missing_values = bridge.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "muai_config_update", "arguments": {}},
            }
        )
        assert missing_values is not None
        self.assertEqual(missing_values["error"]["code"], INVALID_PARAMS)

        non_dict_values = bridge.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "muai_config_update", "arguments": {"values": ["bad"]}},
            }
        )
        assert non_dict_values is not None
        self.assertEqual(non_dict_values["error"]["code"], INVALID_PARAMS)

        extra_config_arg = bridge.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "muai_config_update",
                    "arguments": {"values": {"A": "1"}, "extra": True},
                },
            }
        )
        assert extra_config_arg is not None
        self.assertEqual(extra_config_arg["error"]["code"], INVALID_PARAMS)

    def test_serve_streams_handles_malformed_json_notifications_and_eof_gracefully(self) -> None:
        client = _StubIpcClient()
        bridge = MuaiMcpBridge(client)

        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "   ",
            "{malformed json",
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "muai_health_check", "arguments": {}},
                }
            ),
        ]
        stdin = io.StringIO("\n".join(lines) + "\n")
        stdout = io.StringIO()

        exit_code = bridge.serve_streams(stdin, stdout)
        self.assertEqual(exit_code, 0)
        self.assertTrue(bridge.initialized)

        emitted = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(emitted), 4)
        self.assertEqual(emitted[0]["id"], 1)
        self.assertEqual(emitted[0]["result"]["serverInfo"], SERVER_INFO)
        self.assertIsNone(emitted[1]["id"])
        self.assertEqual(emitted[1]["error"]["code"], PARSE_ERROR)
        self.assertEqual(emitted[2], {"jsonrpc": "2.0", "id": 2, "result": {}})
        self.assertEqual(emitted[3]["id"], 3)
        self.assertFalse(emitted[3]["result"]["isError"])

        # EOF 退出绝不触发 stop/restart 等修改 Supervisor 的操作
        self.assertEqual(client.calls, [("health_check", None)])

    def test_cli_main_exits_cleanly_on_eof(self) -> None:
        fake_stdin = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}) + "\n")
        fake_stdout = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch("sys.stdin", fake_stdin),
            patch("sys.stdout", fake_stdout),
        ):
            code = main(["--project-root", tmp_dir, "--timeout", "2.0"])
        self.assertEqual(code, 0)
        output = json.loads(fake_stdout.getvalue().strip())
        self.assertEqual(output, {"jsonrpc": "2.0", "id": 99, "result": {}})


if __name__ == "__main__":
    unittest.main()
