"""面向 MUAI Supervisor 的标准 MCP stdio JSON-RPC 2.0 桥接服务（纯标准库）。

职责：
- 通过标准输入/输出（newline-delimited JSON-RPC 2.0）实现宿主无关的 MCP 协议生命周期与工具调用（`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`）。
- 复用 `tools.muai_ipc_client.MuaiIpcClient` 将 Supervisor 的 8 个只读/控制操作暴露为结构化 MCP 工具，并提供明确的 JSON Schema。
- 将发现文件缺失/过期、断连、超时、鉴权失败与子进程崩溃等 IPC 异常稳定映射为 `isError: true` 的脱敏结构化结果，绝不阻塞 Supervisor 或导致桥接进程崩溃；stdin EOF 时优雅退出。

明确不负责：
- 不直接读写 `ChatRobot/.env`、SQLite 或导入 `src/core/*`。
- 不拉起、托管或停止 Supervisor 进程本身，也不包含任何单一宿主的私有 API。

对外入口：
- `TOOL_DEFINITIONS`、`MuaiMcpBridge`、`build_arg_parser`、`main`
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TextIO

if __package__ in {None, ""}:
    _PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
    if _PROJECT_ROOT not in sys.path:
        sys.path.insert(0, _PROJECT_ROOT)

from tools.muai_ipc_client import (
    DEFAULT_TIMEOUT_SECONDS,
    IpcError,
    IpcErrorCode,
    IpcResponse,
    MuaiIpcClient,
)

JSONRPC_VERSION = "2.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
SERVER_INFO: dict[str, str] = {
    "name": "muai-supervisor-bridge",
    "version": "0.1.0",
}

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

_EMPTY_OBJECT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}

TOOL_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "muai_status",
        "description": "Query current MUAI Supervisor and child process runtime status.",
        "inputSchema": copy.deepcopy(_EMPTY_OBJECT_SCHEMA),
    },
    {
        "name": "muai_start",
        "description": "Start the MUAI child process via the running Supervisor.",
        "inputSchema": copy.deepcopy(_EMPTY_OBJECT_SCHEMA),
    },
    {
        "name": "muai_stop",
        "description": "Gracefully stop the MUAI child process via the running Supervisor.",
        "inputSchema": copy.deepcopy(_EMPTY_OBJECT_SCHEMA),
    },
    {
        "name": "muai_restart",
        "description": "Restart the MUAI child process via the running Supervisor.",
        "inputSchema": copy.deepcopy(_EMPTY_OBJECT_SCHEMA),
    },
    {
        "name": "muai_logs",
        "description": "Retrieve recent MUAI and Supervisor log entries.",
        "inputSchema": copy.deepcopy(_EMPTY_OBJECT_SCHEMA),
    },
    {
        "name": "muai_config_get",
        "description": "Read allowlisted and redacted MUAI configuration values via Supervisor.",
        "inputSchema": copy.deepcopy(_EMPTY_OBJECT_SCHEMA),
    },
    {
        "name": "muai_config_update",
        "description": "Update allowlisted MUAI configuration values via Supervisor.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "values": {
                    "type": "object",
                    "description": "Key-value map of allowlisted configuration items to update.",
                },
            },
            "required": ["values"],
            "additionalProperties": False,
        },
    },
    {
        "name": "muai_health_check",
        "description": "Run a health check against the MUAI Supervisor and child process.",
        "inputSchema": copy.deepcopy(_EMPTY_OBJECT_SCHEMA),
    },
)

_NO_ARG_TOOL_TO_CLIENT_METHOD: dict[str, str] = {
    "muai_status": "status",
    "muai_start": "start",
    "muai_stop": "stop",
    "muai_restart": "restart",
    "muai_logs": "logs",
    "muai_config_get": "config_get",
    "muai_health_check": "health_check",
}

_TOOL_TO_IPC_METHOD: dict[str, str] = {
    "muai_status": "status",
    "muai_start": "start",
    "muai_stop": "stop",
    "muai_restart": "restart",
    "muai_logs": "logs",
    "muai_config_get": "config.get",
    "muai_config_update": "config.update",
    "muai_health_check": "health_check",
}


def _is_valid_jsonrpc_id(value: Any) -> bool:
    return (
        value is None
        or isinstance(value, str)
        or (isinstance(value, int) and not isinstance(value, bool))
    )


def _jsonrpc_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "result": result,
    }


def _jsonrpc_error(
    request_id: Any,
    code: int,
    message: str,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    error_obj: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error_obj["data"] = data
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "error": error_obj,
    }


def _format_tool_result(response: IpcResponse) -> dict[str, Any]:
    payload = response.to_dict()
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False),
            }
        ],
        "structuredContent": payload,
        "isError": not response.ok,
    }


class MuaiMcpBridge:
    """基于纯标准库实现的 MCP stdio JSON-RPC 2.0 桥接器。"""

    def __init__(self, client: MuaiIpcClient) -> None:
        self.client = client
        self.initialized = False

    def handle_message(self, payload: Any) -> dict[str, Any] | None:
        """处理单条已解析的 JSON-RPC 2.0 消息；通知类消息返回 None。"""
        if not isinstance(payload, dict):
            return _jsonrpc_error(None, INVALID_REQUEST, "JSON-RPC request must be an object")

        has_id = "id" in payload
        raw_id = payload.get("id")
        if has_id and not _is_valid_jsonrpc_id(raw_id):
            return _jsonrpc_error(None, INVALID_REQUEST, "Invalid JSON-RPC id")
        request_id = raw_id if has_id else None

        if payload.get("jsonrpc") != JSONRPC_VERSION:
            return _jsonrpc_error(
                request_id,
                INVALID_REQUEST,
                'Field "jsonrpc" must be "2.0"',
            )

        method = payload.get("method")
        if not isinstance(method, str) or not method.strip():
            return _jsonrpc_error(
                request_id,
                INVALID_REQUEST,
                'Field "method" must be a non-empty string',
            )

        params = payload.get("params")
        if params is not None and not isinstance(params, dict):
            if not has_id:
                return None
            return _jsonrpc_error(
                request_id,
                INVALID_PARAMS,
                'Field "params" must be an object when provided',
            )
        normalized_params: dict[str, Any] = params or {}

        if method == "notifications/initialized":
            self.initialized = True
            return None

        if not has_id:
            return None

        if method == "initialize":
            return _jsonrpc_result(request_id, self._handle_initialize(normalized_params))
        if method == "ping":
            return _jsonrpc_result(request_id, {})
        if method == "tools/list":
            return _jsonrpc_result(
                request_id,
                {"tools": [copy.deepcopy(tool) for tool in TOOL_DEFINITIONS]},
            )
        if method == "tools/call":
            return self._handle_tools_call(request_id, normalized_params)

        return _jsonrpc_error(request_id, METHOD_NOT_FOUND, f"Method not found: {method}")

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
            protocol_version = requested
        else:
            protocol_version = DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": protocol_version,
            "capabilities": {"tools": {}},
            "serverInfo": dict(SERVER_INFO),
        }

    def _handle_tools_call(
        self,
        request_id: Any,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return _jsonrpc_error(
                request_id,
                INVALID_PARAMS,
                'tools/call requires a non-empty string "name"',
            )
        tool_name = tool_name.strip()

        raw_arguments = params.get("arguments")
        if raw_arguments is None:
            arguments: dict[str, Any] = {}
        elif isinstance(raw_arguments, dict):
            arguments = raw_arguments
        else:
            return _jsonrpc_error(
                request_id,
                INVALID_PARAMS,
                'tools/call "arguments" must be an object',
            )

        if tool_name in _NO_ARG_TOOL_TO_CLIENT_METHOD:
            if arguments:
                unexpected = ", ".join(sorted(str(k) for k in arguments))
                return _jsonrpc_error(
                    request_id,
                    INVALID_PARAMS,
                    f"Tool {tool_name} does not accept arguments: {unexpected}",
                )
            client_attr = _NO_ARG_TOOL_TO_CLIENT_METHOD[tool_name]
            invoker: Callable[[], IpcResponse] = getattr(self.client, client_attr)
            response = self._invoke_client(tool_name, invoker)
            return _jsonrpc_result(request_id, _format_tool_result(response))

        if tool_name == "muai_config_update":
            unexpected_keys = sorted(str(k) for k in arguments if k != "values")
            if unexpected_keys:
                return _jsonrpc_error(
                    request_id,
                    INVALID_PARAMS,
                    f"Unexpected arguments for muai_config_update: {', '.join(unexpected_keys)}",
                )
            values = arguments.get("values")
            if not isinstance(values, dict):
                return _jsonrpc_error(
                    request_id,
                    INVALID_PARAMS,
                    'muai_config_update requires an object "values" argument',
                )
            response = self._invoke_client(
                tool_name,
                lambda: self.client.config_update(values),
            )
            return _jsonrpc_result(request_id, _format_tool_result(response))

        return _jsonrpc_error(request_id, INVALID_PARAMS, f"Unknown tool: {tool_name}")

    @staticmethod
    def _invoke_client(
        tool_name: str,
        invoker: Callable[[], IpcResponse],
    ) -> IpcResponse:
        try:
            return invoker()
        except Exception as exc:  # noqa: BLE001
            return IpcResponse(
                ok=False,
                method=_TOOL_TO_IPC_METHOD.get(tool_name, tool_name),
                request_id="",
                error=IpcError(
                    code=IpcErrorCode.SUPERVISOR_ERROR,
                    message=f"Bridge failed to invoke Supervisor IPC: {type(exc).__name__}",
                ),
            )

    def serve_streams(self, stdin: TextIO, stdout: TextIO) -> int:
        """按行读取 JSON-RPC 2.0 请求并写回响应，stdin EOF 时优雅退出。"""
        for raw_line in stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError as exc:
                response: dict[str, Any] | None = _jsonrpc_error(
                    None,
                    PARSE_ERROR,
                    f"Parse error: {exc.msg}",
                )
            else:
                response = self.handle_message(parsed)

            if response is None:
                continue

            try:
                stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                stdout.flush()
            except BrokenPipeError:
                return 0
        return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="muai_mcp_bridge",
        description="Standard MCP stdio JSON-RPC 2.0 bridge for MUAI Supervisor IPC.",
    )
    parser.add_argument(
        "--project-root",
        type=Path,
        default=None,
        help="Path to ChatRobot project root (defaults to repository ChatRobot/).",
    )
    parser.add_argument(
        "--discovery-path",
        type=Path,
        default=None,
        help="Explicit path to runtime/supervisor_ipc.json discovery file.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"IPC request timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS}).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout must be greater than 0")
    client = MuaiIpcClient(
        project_root=args.project_root,
        discovery_path=args.discovery_path,
        timeout_seconds=args.timeout,
    )
    bridge = MuaiMcpBridge(client)
    try:
        return bridge.serve_streams(sys.stdin, sys.stdout)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
