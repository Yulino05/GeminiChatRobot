"""宿主无关的 MUAI Supervisor 本机 IPC 客户端（纯标准库）。

职责：
- 每次调用按需读取 `runtime/supervisor_ipc.json` 发现文件，自动适配 Supervisor 重启后的新端口与新 Token。
- 通过 `POST /rpc`（`protocol_version: 1`、随机 `request_id`、`Authorization: Bearer <token>`、有界超时）调用 Supervisor 全部 8 个标准控制操作。
- 返回不可变结构化 DTO（`IpcResponse` / `IpcError` / `IpcErrorCode`），对错误消息与详情执行 Token 脱敏，不向调用方抛出未捕获的传输异常。

明确不负责：
- 不直接读写 `ChatRobot/.env`、SQLite 或任何核心层模块（`src/core/*`）。
- 不托管或拉起 Supervisor 进程，也不包含任何宿主（CLI / MCP / GUI）专属格式化逻辑。

对外入口：
- `IpcErrorCode`、`DiscoveryInfo`、`IpcError`、`IpcResponse`、`redact_token`、`MuaiIpcClient`
"""

from __future__ import annotations

import http.client
import json
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TIMEOUT_SECONDS = 5.0
PROTOCOL_VERSION = 1
DISCOVERY_RELATIVE_PATH = Path("runtime") / "supervisor_ipc.json"
REDACTED_TOKEN = "<redacted>"


class IpcErrorCode(StrEnum):
    DISCOVERY_MISSING = "discovery_missing"
    DISCOVERY_INVALID = "discovery_invalid"
    DISCOVERY_STALE = "discovery_stale"
    TIMEOUT = "timeout"
    UNAUTHORIZED = "unauthorized"
    INVALID_REQUEST = "invalid_request"
    INVALID_CONFIG = "invalid_config"
    SUPERVISOR_ERROR = "supervisor_error"
    CHILD_CRASHED = "child_crashed"
    PROTOCOL_ERROR = "protocol_error"


@dataclass(frozen=True)
class DiscoveryInfo:
    pid: int
    host: str
    port: int
    token: str = field(repr=False)
    protocol_version: int


@dataclass(frozen=True)
class IpcError:
    code: IpcErrorCode
    message: str
    http_status: int | None = None
    details: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code.value,
            "message": self.message,
        }
        if self.http_status is not None:
            payload["http_status"] = self.http_status
        if self.details is not None:
            payload["details"] = self.details
        return payload


@dataclass(frozen=True)
class IpcResponse:
    ok: bool
    method: str
    request_id: str
    result: dict[str, Any] | None = None
    error: IpcError | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "method": self.method,
            "request_id": self.request_id,
        }
        if self.result is not None:
            payload["result"] = self.result
        if self.error is not None:
            payload["error"] = self.error.to_dict()
        return payload


def redact_token(text: str, token: str | None) -> str:
    """将文本中的敏感 Token 替换为占位符，防止泄露到日志或错误 DTO。"""
    if not token:
        return text
    return text.replace(token, REDACTED_TOKEN)


def _redact_value(value: Any, token: str | None) -> Any:
    if not token:
        return value
    if isinstance(value, str):
        return redact_token(value, token)
    if isinstance(value, dict):
        return {redact_token(str(k), token): _redact_value(v, token) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(item, token) for item in value]
    return value


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class _DiscoveryLoadError(Exception):
    def __init__(self, code: IpcErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class MuaiIpcClient:
    """面向 MUAI Supervisor 的纯标准库 JSON-RPC over HTTP 客户端。"""

    def __init__(
        self,
        project_root: Path | None = None,
        discovery_path: Path | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须大于 0")
        self.project_root = (
            Path(project_root).resolve() if project_root is not None else DEFAULT_PROJECT_ROOT
        )
        self.discovery_path = (
            Path(discovery_path)
            if discovery_path is not None
            else self.project_root / DISCOVERY_RELATIVE_PATH
        )
        self.timeout_seconds = float(timeout_seconds)

    def read_discovery(self) -> DiscoveryInfo:
        """读取并校验 Supervisor 发现文件，失败时抛出内部 _DiscoveryLoadError。"""
        try:
            raw_text = self.discovery_path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise _DiscoveryLoadError(
                IpcErrorCode.DISCOVERY_MISSING,
                f"未找到 Supervisor 发现文件：{self.discovery_path}",
            ) from exc
        except OSError as exc:
            raise _DiscoveryLoadError(
                IpcErrorCode.DISCOVERY_INVALID,
                f"无法读取 Supervisor 发现文件：{exc}",
            ) from exc

        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise _DiscoveryLoadError(
                IpcErrorCode.DISCOVERY_INVALID,
                f"Supervisor 发现文件不是有效 JSON：{exc.msg}",
            ) from exc

        if not isinstance(payload, dict):
            raise _DiscoveryLoadError(
                IpcErrorCode.DISCOVERY_INVALID,
                "Supervisor 发现文件根节点必须是 JSON 对象",
            )

        required = ("pid", "host", "port", "token", "protocol_version")
        missing = [key for key in required if key not in payload]
        if missing:
            raise _DiscoveryLoadError(
                IpcErrorCode.DISCOVERY_INVALID,
                f"Supervisor 发现文件缺少必需字段：{', '.join(missing)}",
            )

        pid = payload["pid"]
        host = payload["host"]
        port = payload["port"]
        token = payload["token"]
        protocol_version = payload["protocol_version"]

        if not _is_strict_int(pid) or pid <= 0:
            raise _DiscoveryLoadError(
                IpcErrorCode.DISCOVERY_INVALID,
                "Supervisor 发现文件中的 pid 非法",
            )
        if not isinstance(host, str) or not host.strip():
            raise _DiscoveryLoadError(
                IpcErrorCode.DISCOVERY_INVALID,
                "Supervisor 发现文件中的 host 非法",
            )
        if not _is_strict_int(port) or not (1 <= port <= 65535):
            raise _DiscoveryLoadError(
                IpcErrorCode.DISCOVERY_INVALID,
                "Supervisor 发现文件中的 port 超出有效范围（1-65535）",
            )
        if not isinstance(token, str) or not token.strip():
            raise _DiscoveryLoadError(
                IpcErrorCode.DISCOVERY_INVALID,
                "Supervisor 发现文件中的 token 非法",
            )
        if not _is_strict_int(protocol_version) or protocol_version != PROTOCOL_VERSION:
            raise _DiscoveryLoadError(
                IpcErrorCode.DISCOVERY_INVALID,
                f"不支持的 Supervisor 协议版本：{protocol_version}",
            )

        return DiscoveryInfo(
            pid=pid,
            host=host.strip(),
            port=port,
            token=token,
            protocol_version=protocol_version,
        )

    def call(self, method: str, params: dict[str, Any] | None = None) -> IpcResponse:
        """发送一次本机 RPC 请求，始终返回结构化 IpcResponse。"""
        request_id = uuid.uuid4().hex
        if not isinstance(method, str) or not method.strip():
            return self._error_response(
                method=str(method),
                request_id=request_id,
                code=IpcErrorCode.INVALID_REQUEST,
                message="method 必须是非空字符串",
            )
        normalized_method = method.strip()
        if params is not None and not isinstance(params, dict):
            return self._error_response(
                method=normalized_method,
                request_id=request_id,
                code=IpcErrorCode.INVALID_REQUEST,
                message="params 必须是字典对象或 None",
            )

        try:
            discovery = self.read_discovery()
        except _DiscoveryLoadError as exc:
            return self._error_response(
                method=normalized_method,
                request_id=request_id,
                code=exc.code,
                message=exc.message,
            )

        return self._call_with_discovery(
            discovery=discovery,
            method=normalized_method,
            params=params or {},
            request_id=request_id,
            allow_crash_probe=True,
        )

    def status(self) -> IpcResponse:
        return self.call("status")

    def start(self) -> IpcResponse:
        return self.call("start")

    def stop(self) -> IpcResponse:
        return self.call("stop")

    def restart(self) -> IpcResponse:
        return self.call("restart")

    def logs(self) -> IpcResponse:
        return self.call("logs")

    def config_get(self) -> IpcResponse:
        return self.call("config.get")

    def config_update(self, values: dict[str, Any]) -> IpcResponse:
        if not isinstance(values, dict):
            return self._error_response(
                method="config.update",
                request_id=uuid.uuid4().hex,
                code=IpcErrorCode.INVALID_REQUEST,
                message="config.update 的 values 必须是对象",
            )
        return self.call("config.update", {"values": values})

    def health_check(self) -> IpcResponse:
        return self.call("health_check")

    def _call_with_discovery(
        self,
        discovery: DiscoveryInfo,
        method: str,
        params: dict[str, Any],
        request_id: str,
        allow_crash_probe: bool,
    ) -> IpcResponse:
        try:
            body_bytes = json.dumps(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "request_id": request_id,
                    "method": method,
                    "params": params,
                },
                ensure_ascii=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.INVALID_REQUEST,
                message=redact_token(f"请求参数无法序列化为 JSON：{exc}", discovery.token),
            )

        connection: http.client.HTTPConnection | None = None
        try:
            connection = http.client.HTTPConnection(
                discovery.host,
                discovery.port,
                timeout=self.timeout_seconds,
            )
            connection.request(
                "POST",
                "/rpc",
                body=body_bytes,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {discovery.token}",
                },
            )
            http_response = connection.getresponse()
            http_status = http_response.status
            raw_body = http_response.read()
        except TimeoutError as exc:
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.TIMEOUT,
                message=redact_token(
                    f"连接 Supervisor 超时（{self.timeout_seconds:.1f}s）：{exc}",
                    discovery.token,
                ),
            )
        except (
            ConnectionRefusedError,
            ConnectionResetError,
            ConnectionAbortedError,
            BrokenPipeError,
            http.client.RemoteDisconnected,
        ) as exc:
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.DISCOVERY_STALE,
                message=redact_token(
                    f"Supervisor 发现文件可能已过期，连接被拒绝或中断：{exc}",
                    discovery.token,
                ),
            )
        except http.client.HTTPException as exc:
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.PROTOCOL_ERROR,
                message=redact_token(f"Supervisor HTTP 协议异常：{exc}", discovery.token),
            )
        except OSError as exc:
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.DISCOVERY_STALE,
                message=redact_token(f"无法连接到 Supervisor：{exc}", discovery.token),
            )
        finally:
            if connection is not None:
                connection.close()

        return self._parse_http_response(
            discovery=discovery,
            method=method,
            request_id=request_id,
            http_status=http_status,
            raw_body=raw_body,
            allow_crash_probe=allow_crash_probe,
        )

    def _parse_http_response(
        self,
        discovery: DiscoveryInfo,
        method: str,
        request_id: str,
        http_status: int,
        raw_body: bytes,
        allow_crash_probe: bool,
    ) -> IpcResponse:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.PROTOCOL_ERROR,
                message=redact_token(f"Supervisor 返回了无效 JSON 响应：{exc}", discovery.token),
                http_status=http_status,
            )

        if not isinstance(payload, dict):
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.PROTOCOL_ERROR,
                message="Supervisor 响应根节点必须是 JSON 对象",
                http_status=http_status,
            )

        ok_flag = payload.get("ok")
        if http_status == 200 and ok_flag is True:
            result = payload.get("result")
            if not isinstance(result, dict):
                return self._error_response(
                    method=method,
                    request_id=request_id,
                    code=IpcErrorCode.PROTOCOL_ERROR,
                    message="Supervisor 成功响应缺少对象类型的 result 字段",
                    http_status=http_status,
                )
            return IpcResponse(
                ok=True,
                method=method,
                request_id=request_id,
                result=result,
            )

        if ok_flag is not False and http_status == 200:
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.PROTOCOL_ERROR,
                message="Supervisor 响应缺少合法的布尔 ok 字段",
                http_status=http_status,
            )

        return self._map_error_payload(
            discovery=discovery,
            method=method,
            request_id=request_id,
            http_status=http_status,
            payload=payload,
            allow_crash_probe=allow_crash_probe,
        )

    def _map_error_payload(
        self,
        discovery: DiscoveryInfo,
        method: str,
        request_id: str,
        http_status: int,
        payload: dict[str, Any],
        allow_crash_probe: bool,
    ) -> IpcResponse:
        raw_error = payload.get("error")
        error_obj = raw_error if isinstance(raw_error, dict) else {}
        server_code = str(error_obj.get("code", "")).strip().lower()
        raw_message = error_obj.get("message")
        message = (
            redact_token(raw_message, discovery.token)
            if isinstance(raw_message, str) and raw_message.strip()
            else ""
        )
        raw_details = error_obj.get("details")
        details: dict[str, Any] | None = (
            _redact_value(raw_details, discovery.token) if isinstance(raw_details, dict) else None
        )

        if http_status == 401 or server_code == "unauthorized":
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.UNAUTHORIZED,
                message=message or "Supervisor 鉴权失败（Bearer Token 无效）",
                http_status=http_status,
                details=details,
            )

        if server_code == "invalid_config":
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.INVALID_CONFIG,
                message=message or "配置项校验失败",
                http_status=http_status,
                details=details,
            )

        if server_code in {"invalid_request", "body_too_large", "not_found"} or http_status in {
            400,
            404,
            413,
        }:
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.INVALID_REQUEST,
                message=message or f"Supervisor 拒绝了请求（{server_code or http_status}）",
                http_status=http_status,
                details=details,
            )

        error_state = str(error_obj.get("state", "")).upper()
        detail_state = str(details.get("state", "")).upper() if details else ""
        if (
            server_code == "child_crashed"
            or error_state in {"FAILED", "CRASHED"}
            or detail_state
            in {
                "FAILED",
                "CRASHED",
            }
        ):
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.CHILD_CRASHED,
                message=message or "MUAI 子进程已崩溃或进入 FAILED 状态",
                http_status=http_status,
                details=details,
            )

        if http_status >= 500 or server_code == "internal_error":
            if method == "start" and allow_crash_probe:
                crashed = self._probe_child_crashed(discovery, request_id, http_status)
                if crashed is not None:
                    return crashed
            return self._error_response(
                method=method,
                request_id=request_id,
                code=IpcErrorCode.SUPERVISOR_ERROR,
                message=message or "Supervisor 内部错误",
                http_status=http_status,
                details=details,
            )

        return self._error_response(
            method=method,
            request_id=request_id,
            code=IpcErrorCode.PROTOCOL_ERROR,
            message=message or f"无法识别的 Supervisor 错误响应（HTTP {http_status}）",
            http_status=http_status,
            details=details,
        )

    def _probe_child_crashed(
        self,
        discovery: DiscoveryInfo,
        request_id: str,
        http_status: int,
    ) -> IpcResponse | None:
        status_resp = self._call_with_discovery(
            discovery=discovery,
            method="status",
            params={},
            request_id=uuid.uuid4().hex,
            allow_crash_probe=False,
        )
        if not status_resp.ok or status_resp.result is None:
            return None
        state = str(status_resp.result.get("state", "")).upper()
        if state not in {"FAILED", "CRASHED"}:
            return None
        return self._error_response(
            method="start",
            request_id=request_id,
            code=IpcErrorCode.CHILD_CRASHED,
            message=f"MUAI 子进程当前处于 {state} 状态，需先人工确认或排查崩溃原因后再启动",
            http_status=http_status,
            details={
                "state": state,
                "crash_count": status_resp.result.get("crash_count"),
            },
        )

    @staticmethod
    def _error_response(
        method: str,
        request_id: str,
        code: IpcErrorCode,
        message: str,
        http_status: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> IpcResponse:
        return IpcResponse(
            ok=False,
            method=method,
            request_id=request_id,
            error=IpcError(
                code=code,
                message=message,
                http_status=http_status,
                details=details,
            ),
        )
