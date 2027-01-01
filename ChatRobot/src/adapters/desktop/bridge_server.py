"""独立桌面陪伴桥接单端口回环 HTTP + WebSocket 服务端（零新增三方依赖）。

职责与边界：
- 仅允许绑定本机回环地址（`127.0.0.1` / `localhost`），启动前经 `validate_desktop_bridge_host`
  与 `parse_desktop_bridge_port` 执行 fail-fast 校验；
- 复用 Python 标准库 `asyncio.start_server` + 既有依赖 `websockets>=13.0` Sans-I/O
  `websockets.server.ServerProtocol` 在同一回环端口同时承载 10 个 `/api/v1/*` HTTP/WS 端点；
- 原子写入发现文件（默认 `ChatRobot/runtime/desktop_bridge.json`），关闭时仅清理匹配当前
  `boot_id` 的发现文件；
- 唯一严格鉴权：所有 HTTP 与 WS 请求必须携带 `Authorization: Bearer <token>` 请求头（经
  `hmac.compare_digest` 校验），严禁任何 URL query 传 Token（出现 `token` 等查询参数即 401）；
- 遵守 WS 4 条硬契约：单调 `(boot_id, event_seq)`、单客户端有界队列 `maxlen=64`（满队即刻断开
  慢客户端不阻塞广播）、单帧 UTF-8 硬上限 `64 KiB`（超限降级轻量失效事件）、幂等关闭；
- 所有错误响应与日志均经 `sanitize_desktop_text` / `sanitize_desktop_payload` 脱敏，零 Token /
  API Key / 宿主绝对路径泄露。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import socket
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from websockets.frames import Frame
from websockets.http11 import Request as WsRequest
from websockets.protocol import State as WsState
from websockets.server import ServerProtocol

from adapters.desktop.dto import (
    DESKTOP_MAX_CHAT_TEXT_CHARS,
    DESKTOP_MAX_WS_PAYLOAD_BYTES,
    DESKTOP_PROTOCOL_VERSION,
    DESKTOP_WS_CLIENT_QUEUE_MAXLEN,
    DesktopDoctorSummary,
    DesktopFeedResult,
    DesktopMemoryCandidateView,
    DesktopStateSnapshot,
    DesktopTouchEvent,
    sanitize_desktop_payload,
    sanitize_desktop_text,
)
from core.config_values import (
    DESKTOP_BRIDGE_HOST_DEFAULT,
    DESKTOP_BRIDGE_PORT_DEFAULT,
    DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_DEFAULT,
    parse_desktop_bridge_port,
    validate_desktop_bridge_host,
)

logger = logging.getLogger("jiqimao.adapter.desktop.bridge")

_MAX_HEADER_BYTES: int = 16 * 1024
_MAX_BODY_BYTES: int = 64 * 1024
_HTTP_READ_TIMEOUT_SECONDS: float = 15.0
_WS_READ_CHUNK_BYTES: int = 16 * 1024
_WS_SHUTDOWN_FLUSH_TIMEOUT_SECONDS: float = 0.5
_MAX_SQLITE_INT64: int = (1 << 63) - 1
_MAX_FOOD_NAME_CHARS: int = 64
_MAX_PENDING_LIMIT: int = 20

_FORBIDDEN_AUTH_QUERY_KEYS: frozenset[str] = frozenset(
    {"token", "access_token", "auth_token", "bearer"}
)
_VALID_WS_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "state_updated",
        "chat_reply",
        "chat_bubble",
        "affect_changed",
        "pending_memory_changed",
        "background_activity",
        "shutdown",
    }
)


@dataclass(frozen=True)
class DesktopBridgeHandlers:
    """桥接 HTTP/WS 端点业务回调集合（由 `DesktopAdapter` 注入，严禁耦合 `core.brain`）。"""

    get_state_snapshot: Callable[[str, int], DesktopStateSnapshot]
    handle_chat_send: Callable[[str], Awaitable[Mapping[str, Any]]]
    handle_feed: Callable[[str | None], Awaitable[DesktopFeedResult]]
    handle_touch: Callable[[DesktopTouchEvent], Awaitable[Mapping[str, Any]]]
    handle_list_pending_memories: Callable[[int], Awaitable[Sequence[DesktopMemoryCandidateView]]]
    handle_approve_memory: Callable[[int], Awaitable[Mapping[str, Any]]]
    handle_reject_memory: Callable[[int], Awaitable[Mapping[str, Any]]]
    handle_doctor_summary: Callable[[], Awaitable[DesktopDoctorSummary]]


@dataclass
class _WsClient:
    """单个已鉴权 WS 连接的有界发送队列与双向传输句柄。"""

    client_id: str
    protocol: ServerProtocol
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    queue: asyncio.Queue[str | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=DESKTOP_WS_CLIENT_QUEUE_MAXLEN)
    )
    protocol_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    writer_task: asyncio.Task[Any] | None = None
    reader_task: asyncio.Task[Any] | None = None
    dropped: bool = False

    def force_close_transport(self) -> None:
        self.dropped = True
        if self.writer_task is not None and not self.writer_task.done():
            self.writer_task.cancel()
        if self.reader_task is not None and not self.reader_task.done():
            self.reader_task.cancel()
        try:
            transport = self.writer.transport
            if transport is not None:
                transport.abort()
            else:
                self.writer.close()
        except Exception:
            pass


class _HttpRequestError(Exception):
    """受控 HTTP 请求错误，用于统一返回脱敏 JSON 错误响应。"""

    def __init__(self, status: HTTPStatus, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = sanitize_desktop_text(message or code, max_chars=240)


def _strict_positive_int(raw: Any, *, field_name: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise _HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_parameter",
            f"{field_name} must be a positive integer",
        )
    if raw <= 0 or raw > _MAX_SQLITE_INT64:
        raise _HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_parameter",
            f"{field_name} must be between 1 and {_MAX_SQLITE_INT64}",
        )
    return raw


def _parse_query_limit(query_pairs: Sequence[tuple[str, str]]) -> int:
    limit = _MAX_PENDING_LIMIT
    for key, val in query_pairs:
        if key != "limit":
            continue
        cleaned = val.strip()
        if not cleaned or len(cleaned) > 4 or not cleaned.isascii() or not cleaned.isdigit():
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_limit",
                "limit must be a positive integer between 1 and 20",
            )
        try:
            parsed = int(cleaned)
        except ValueError as exc:
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_limit",
                "limit must be a positive integer between 1 and 20",
            ) from exc
        if parsed <= 0 or parsed > _MAX_PENDING_LIMIT:
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_limit",
                "limit must be a positive integer between 1 and 20",
            )
        limit = parsed
    return limit


def _format_http_json_response(
    status: HTTPStatus,
    payload: Mapping[str, Any],
    *,
    extra_headers: Mapping[str, str] | None = None,
) -> bytes:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    lines = [
        f"HTTP/1.1 {status.value} {status.phrase}",
        "Content-Type: application/json; charset=utf-8",
        f"Content-Length: {len(body)}",
        "Cache-Control: no-store",
        "Connection: close",
    ]
    if extra_headers:
        for k, v in extra_headers.items():
            lines.append(f"{k}: {v}")
    header_blob = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
    return header_blob + body


class DesktopBridgeServer:
    """仅监听本机回环的单端口 HTTP + WebSocket 鉴权桥接服务端。"""

    def __init__(
        self,
        *,
        host: str = DESKTOP_BRIDGE_HOST_DEFAULT,
        port: int = DESKTOP_BRIDGE_PORT_DEFAULT,
        discovery_path: Path,
        handlers: DesktopBridgeHandlers,
        state_push_min_interval_seconds: float = DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_DEFAULT,
        boot_id: str | None = None,
        token: str | None = None,
    ) -> None:
        # fail-fast 校验：非回环地址或越界端口在构造阶段即拒绝
        self._host: str = validate_desktop_bridge_host(host)
        self._requested_port: int = parse_desktop_bridge_port(
            port, default=DESKTOP_BRIDGE_PORT_DEFAULT
        )
        self._discovery_path: Path = Path(discovery_path)
        self._handlers: DesktopBridgeHandlers = handlers
        self._state_push_min_interval_seconds: float = max(
            0.0, float(state_push_min_interval_seconds)
        )
        self._boot_id: str = str(boot_id or uuid.uuid4())
        self._token: str = str(token or secrets.token_urlsafe(32))
        self._started_at: int = 0
        self._bound_port: int = 0
        self._event_seq: int = 0
        self._last_state_push_mono: float = 0.0
        self._server: asyncio.Server | None = None
        self._ws_clients: dict[str, _WsClient] = {}
        self._active_http_tasks: set[asyncio.Task[Any]] = set()
        self._started: bool = False
        self._closed: bool = False

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._bound_port

    @property
    def boot_id(self) -> str:
        return self._boot_id

    @property
    def token(self) -> str:
        return self._token

    @property
    def discovery_path(self) -> Path:
        return self._discovery_path

    @property
    def event_seq(self) -> int:
        return self._event_seq

    @property
    def is_running(self) -> bool:
        return self._started and not self._closed and self._server is not None

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def ws_client_count(self) -> int:
        return len(self._ws_clients)

    def update_state_push_min_interval(self, interval_seconds: float) -> None:
        self._state_push_min_interval_seconds = max(0.0, float(interval_seconds))

    async def start(self) -> None:
        """校验回环地址、绑定端口并原子写入发现文件（幂等）。"""
        if self._closed:
            raise RuntimeError("DesktopBridgeServer 已关闭，无法重复启动")
        if self._started:
            return
        # 再次 fail-fast 校验，确保运行期无法绕过回环边界
        bind_host = validate_desktop_bridge_host(self._host)
        bind_port = parse_desktop_bridge_port(
            self._requested_port, default=DESKTOP_BRIDGE_PORT_DEFAULT
        )
        server = await asyncio.start_server(
            self._on_tcp_connect,
            host=bind_host,
            port=bind_port,
            family=socket.AF_INET,
        )
        sockets = server.sockets or ()
        if not sockets:
            server.close()
            await server.wait_closed()
            raise OSError("DesktopBridgeServer 绑定失败：未获取到监听 socket")
        sockname = sockets[0].getsockname()
        self._bound_port = int(sockname[1])
        self._started_at = int(time.time())
        self._server = server
        self._started = True
        try:
            self._write_discovery_file_atomic()
        except Exception:
            self._started = False
            self._server = None
            server.close()
            await server.wait_closed()
            raise
        logger.info(
            "桌面陪伴回环桥接已启动 (host=%s, port=%d, boot_id=%s, protocol=v%d)",
            self._host,
            self._bound_port,
            self._boot_id[:8],
            DESKTOP_PROTOCOL_VERSION,
        )

    def _write_discovery_file_atomic(self) -> None:
        payload = {
            "protocol_version": DESKTOP_PROTOCOL_VERSION,
            "boot_id": self._boot_id,
            "pid": os.getpid(),
            "host": self._host,
            "port": self._bound_port,
            "token": self._token,
            "started_at": self._started_at,
        }
        self._discovery_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_name = f".{self._discovery_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        tmp_path = self._discovery_path.parent / tmp_name
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        fd = -1
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            fd = os.open(str(tmp_path), flags, 0o600)
            with os.fdopen(fd, "wb") as fp:
                fd = -1
                fp.write(data)
                fp.flush()
                os.fsync(fp.fileno())
            if os.name != "nt":
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
            os.replace(tmp_path, self._discovery_path)
            if os.name != "nt":
                try:
                    os.chmod(self._discovery_path, 0o600)
                except OSError:
                    pass
        except Exception:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise

    def _remove_discovery_file_if_owned(self) -> None:
        try:
            if not self._discovery_path.is_file():
                return
            raw = self._discovery_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping) and parsed.get("boot_id") == self._boot_id:
                self._discovery_path.unlink(missing_ok=True)
        except Exception as exc:
            logger.debug(
                "清理桌面桥接发现文件失败（已忽略）: %s",
                sanitize_desktop_text(str(exc), max_chars=160),
            )

    def broadcast_event(
        self,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
    ) -> int:
        """向所有已连接 WS 客户端广播单调递增事件（遵守 64KiB 上限与满队断慢客户端）。"""
        if event_type not in _VALID_WS_EVENT_TYPES:
            raise ValueError(f"unsupported desktop ws event type: {event_type!r}")
        self._event_seq += 1
        seq = self._event_seq
        ts = int(time.time())
        clean_payload = sanitize_desktop_payload(
            dict(payload) if isinstance(payload, Mapping) else {},
            max_str_chars=DESKTOP_MAX_CHAT_TEXT_CHARS,
        )
        # 协议不变量：state_updated 快照内层 event_seq/boot_id 与外层信封严格由服务端原子对齐。
        if (
            event_type == "state_updated"
            and isinstance(clean_payload, dict)
            and not clean_payload.get("invalidated")
            and "event_seq" in clean_payload
        ):
            clean_payload = dict(clean_payload)
            clean_payload["event_seq"] = seq
            clean_payload["boot_id"] = self._boot_id
        envelope: dict[str, Any] = {
            "protocol_version": DESKTOP_PROTOCOL_VERSION,
            "boot_id": self._boot_id,
            "event_seq": seq,
            "type": event_type,
            "ts": ts,
            "payload": clean_payload,
        }
        encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > DESKTOP_MAX_WS_PAYLOAD_BYTES:
            envelope = {
                "protocol_version": DESKTOP_PROTOCOL_VERSION,
                "boot_id": self._boot_id,
                "event_seq": seq,
                "type": "state_updated",
                "ts": ts,
                "payload": {
                    "invalidated": True,
                    "reason": "payload_too_large",
                    "original_type": event_type,
                },
            }
            encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))

        if not self._ws_clients:
            return seq

        slow_clients: list[_WsClient] = []
        for client in list(self._ws_clients.values()):
            if client.dropped:
                slow_clients.append(client)
                continue
            try:
                client.queue.put_nowait(encoded)
            except asyncio.QueueFull:
                slow_clients.append(client)

        for slow in slow_clients:
            self._evict_slow_client(slow)
        return seq

    def broadcast_state_updated(
        self,
        payload: Mapping[str, Any] | None = None,
        *,
        force: bool = False,
    ) -> int | None:
        """按 `state_push_min_interval_seconds` 节流推送 `state_updated`（交互动作可 `force=True`）。"""
        now_mono = time.monotonic()
        if (
            not force
            and self._last_state_push_mono > 0.0
            and (now_mono - self._last_state_push_mono) < self._state_push_min_interval_seconds
        ):
            return None
        self._last_state_push_mono = now_mono
        return self.broadcast_event("state_updated", payload)

    def _evict_slow_client(self, client: _WsClient) -> None:
        self._ws_clients.pop(client.client_id, None)
        if not client.dropped:
            logger.warning(
                "桌面 WS 慢客户端发送队列已满 (maxlen=%d)，已主动断开以避免阻塞主循环 (client=%s)",
                DESKTOP_WS_CLIENT_QUEUE_MAXLEN,
                client.client_id,
            )
        client.force_close_transport()

    async def shutdown(self) -> None:
        """幂等关闭：推送 shutdown 事件、优雅关闭 WS 与监听套接字并清理归属发现文件。"""
        if self._closed:
            return
        self._closed = True

        # 1. 通知所有已连接 WS 客户端即将停机
        clients = list(self._ws_clients.values())
        if clients:
            self.broadcast_event("shutdown", {"reason": "server_shutdown"})
            for client in clients:
                if not client.dropped:
                    try:
                        client.queue.put_nowait(None)
                    except asyncio.QueueFull:
                        client.force_close_transport()
            tasks: list[asyncio.Task[Any]] = []
            for client in clients:
                if client.writer_task is not None and not client.writer_task.done():
                    tasks.append(client.writer_task)
            if tasks:
                _, pending = await asyncio.wait(tasks, timeout=_WS_SHUTDOWN_FLUSH_TIMEOUT_SECONDS)
                for task in pending:
                    task.cancel()
            for client in clients:
                self._ws_clients.pop(client.client_id, None)
                client.force_close_transport()
            all_ws_tasks = [
                t
                for client in clients
                for t in (client.writer_task, client.reader_task)
                if t is not None
            ]
            if all_ws_tasks:
                await asyncio.gather(*all_ws_tasks, return_exceptions=True)

        # 2. 停止接收新连接
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                pass

        # 3. 取消残余在途 HTTP 句柄
        if self._active_http_tasks:
            for task in list(self._active_http_tasks):
                if not task.done():
                    task.cancel()
            await asyncio.gather(*list(self._active_http_tasks), return_exceptions=True)
            self._active_http_tasks.clear()

        # 4. 仅在发现文件仍属于当前 boot_id 时移除
        self._remove_discovery_file_if_owned()
        logger.info("桌面陪伴回环桥接已关闭 (boot_id=%s)", self._boot_id[:8])

    async def close(self) -> None:
        await self.shutdown()

    async def _on_tcp_connect(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._active_http_tasks.add(task)
        try:
            await self._handle_connection(reader, writer)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(
                "桌面桥接连接处理异常（已隔离）: %s",
                sanitize_desktop_text(str(exc), max_chars=160),
            )
            try:
                writer.close()
            except Exception:
                pass
        finally:
            if task is not None:
                self._active_http_tasks.discard(task)

    async def _read_http_head(self, reader: asyncio.StreamReader) -> bytes | None:
        """读取有界 HTTP 请求头（上限 16 KiB），返回包含末尾 `\r\n\r\n` 的原始字节。"""
        buf = bytearray()
        while True:
            remaining = (_MAX_HEADER_BYTES + 4) - len(buf)
            if remaining <= 0:
                raise _HttpRequestError(
                    HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE,
                    "headers_too_large",
                    "request headers exceed 16 KiB limit",
                )
            try:
                chunk = await asyncio.wait_for(
                    reader.read(min(4096, remaining)),
                    timeout=_HTTP_READ_TIMEOUT_SECONDS,
                )
            except TimeoutError as exc:
                raise _HttpRequestError(
                    HTTPStatus.REQUEST_TIMEOUT,
                    "read_timeout",
                    "request header read timed out",
                ) from exc
            if not chunk:
                return None if not buf else bytes(buf)
            buf.extend(chunk)
            sep_idx = buf.find(b"\r\n\r\n")
            if sep_idx != -1:
                if sep_idx > _MAX_HEADER_BYTES:
                    raise _HttpRequestError(
                        HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE,
                        "headers_too_large",
                        "request headers exceed 16 KiB limit",
                    )
                return bytes(buf)
            if len(buf) > _MAX_HEADER_BYTES:
                raise _HttpRequestError(
                    HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE,
                    "headers_too_large",
                    "request headers exceed 16 KiB limit",
                )

    @staticmethod
    def _parse_head(raw_head: bytes) -> tuple[str, str, dict[str, str], bytes]:
        sep_idx = raw_head.find(b"\r\n\r\n")
        if sep_idx == -1:
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "malformed_http",
                "incomplete HTTP request headers",
            )
        head_bytes = raw_head[:sep_idx]
        leftover = raw_head[sep_idx + 4 :]
        try:
            head_text = head_bytes.decode("iso-8859-1")
        except UnicodeDecodeError as exc:
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "malformed_http",
                "invalid HTTP header encoding",
            ) from exc
        lines = head_text.split("\r\n")
        if not lines or not lines[0].strip():
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "malformed_http",
                "empty HTTP request line",
            )
        parts = lines[0].split(" ")
        if len(parts) != 3:
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "malformed_http",
                "malformed HTTP request line",
            )
        method, target, version = parts
        if not version.startswith("HTTP/1."):
            raise _HttpRequestError(
                HTTPStatus.HTTP_VERSION_NOT_SUPPORTED,
                "unsupported_http_version",
                "only HTTP/1.x is supported",
            )
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" not in line:
                raise _HttpRequestError(
                    HTTPStatus.BAD_REQUEST,
                    "malformed_header",
                    "malformed HTTP header line",
                )
            key, val = line.split(":", 1)
            k_norm = key.strip().lower()
            v_norm = val.strip()
            if k_norm in headers:
                # 安全拒绝重复 Authorization 头
                if k_norm == "authorization":
                    raise _HttpRequestError(
                        HTTPStatus.UNAUTHORIZED,
                        "unauthorized",
                        "duplicate Authorization header is forbidden",
                    )
                headers[k_norm] = f"{headers[k_norm]}, {v_norm}"
            else:
                headers[k_norm] = v_norm
        return method.upper(), target, headers, leftover

    def _authenticate_request(
        self,
        query_pairs: Sequence[tuple[str, str]],
        headers: Mapping[str, str],
    ) -> None:
        """唯一严格鉴权：禁止 URL query 传 Token，强制 `Authorization: Bearer <token>`。"""
        for key, _ in query_pairs:
            if key.strip().lower() in _FORBIDDEN_AUTH_QUERY_KEYS:
                raise _HttpRequestError(
                    HTTPStatus.UNAUTHORIZED,
                    "query_token_forbidden",
                    "token query parameter is forbidden; use Authorization Bearer header",
                )
        auth_header = headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            raise _HttpRequestError(
                HTTPStatus.UNAUTHORIZED,
                "unauthorized",
                "missing or invalid Authorization Bearer header",
            )
        provided = auth_header[len("Bearer ") :]
        if not provided or not hmac.compare_digest(provided, self._token):
            raise _HttpRequestError(
                HTTPStatus.UNAUTHORIZED,
                "unauthorized",
                "invalid Authorization Bearer token",
            )

    async def _send_http_json(
        self,
        writer: asyncio.StreamWriter,
        status: HTTPStatus,
        payload: Mapping[str, Any],
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        try:
            writer.write(_format_http_json_response(status, payload, extra_headers=extra_headers))
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _read_http_body(
        self,
        reader: asyncio.StreamReader,
        headers: Mapping[str, str],
        leftover: bytes,
    ) -> bytes:
        if "transfer-encoding" in headers:
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "unsupported_transfer_encoding",
                "chunked transfer encoding is not supported",
            )
        raw_len = headers.get("content-length")
        if raw_len is None:
            if len(leftover) > _MAX_BODY_BYTES:
                raise _HttpRequestError(
                    HTTPStatus.CONTENT_TOO_LARGE,
                    "payload_too_large",
                    "request body exceeds 64 KiB limit",
                )
            return leftover
        cleaned = raw_len.strip()
        if not cleaned or len(cleaned) > 10 or not cleaned.isascii() or not cleaned.isdigit():
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_content_length",
                "invalid Content-Length header",
            )
        try:
            content_length = int(cleaned)
        except ValueError as exc:
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_content_length",
                "invalid Content-Length header",
            ) from exc
        if content_length > _MAX_BODY_BYTES:
            raise _HttpRequestError(
                HTTPStatus.CONTENT_TOO_LARGE,
                "payload_too_large",
                "request body exceeds 64 KiB limit",
            )
        if len(leftover) >= content_length:
            return leftover[:content_length]
        need = content_length - len(leftover)
        try:
            rest = await asyncio.wait_for(
                reader.readexactly(need),
                timeout=_HTTP_READ_TIMEOUT_SECONDS,
            )
        except (TimeoutError, asyncio.IncompleteReadError) as exc:
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "incomplete_body",
                "incomplete HTTP request body",
            ) from exc
        return leftover + rest

    @staticmethod
    def _parse_json_object(body: bytes, *, allow_empty: bool = False) -> dict[str, Any]:
        if not body or not body.strip():
            if allow_empty:
                return {}
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_json",
                "request body must be a JSON object",
            )
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_json",
                "malformed JSON body",
            ) from exc
        if not isinstance(parsed, dict):
            raise _HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_json",
                "JSON body root must be an object",
            )
        return parsed

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_head = await self._read_http_head(reader)
            if raw_head is None:
                writer.close()
                return
            method, target, headers, leftover = self._parse_head(raw_head)
            parsed_url = urlsplit(target)
            path = parsed_url.path or "/"
            query_pairs = parse_qsl(parsed_url.query, keep_blank_values=True)

            # 强制鉴权：涵盖全部 HTTP 端点与 WS 握手
            self._authenticate_request(query_pairs, headers)

            connection_tokens = {
                tok.strip().lower()
                for tok in headers.get("connection", "").split(",")
                if tok.strip()
            }
            is_ws_upgrade = (
                headers.get("upgrade", "").strip().lower() == "websocket"
                and "upgrade" in connection_tokens
            )
            if path == "/api/v1/events":
                if method != "GET":
                    raise _HttpRequestError(
                        HTTPStatus.METHOD_NOT_ALLOWED,
                        "method_not_allowed",
                        "GET is required for /api/v1/events",
                    )
                if not is_ws_upgrade:
                    raise _HttpRequestError(
                        HTTPStatus.UPGRADE_REQUIRED,
                        "upgrade_required",
                        "WebSocket upgrade is required for /api/v1/events",
                    )
                # 将完整原始 HTTP 请求头（不含多余体字节）交给 websockets Sans-I/O
                sep_idx = raw_head.find(b"\r\n\r\n")
                raw_handshake = raw_head[: sep_idx + 4]
                await self._handle_websocket(reader, writer, raw_handshake, leftover)
                return

            body = await self._read_http_body(reader, headers, leftover)
            status, response_payload = await self._dispatch_http(
                method=method,
                path=path,
                query_pairs=query_pairs,
                body=body,
            )
            await self._send_http_json(writer, status, response_payload)
        except _HttpRequestError as exc:
            extra = (
                {"WWW-Authenticate": "Bearer"}
                if exc.status is HTTPStatus.UNAUTHORIZED
                else (
                    {"Upgrade": "websocket"} if exc.status is HTTPStatus.UPGRADE_REQUIRED else None
                )
            )
            await self._send_http_json(
                writer,
                exc.status,
                {"ok": False, "error": exc.code, "message": exc.message},
                extra_headers=extra,
            )
        except asyncio.CancelledError:
            try:
                writer.close()
            except Exception:
                pass
            raise
        except Exception as exc:
            safe_err = sanitize_desktop_text(str(exc), max_chars=200) or "internal_error"
            logger.warning("桌面桥接处理请求异常: %s", safe_err)
            await self._send_http_json(
                writer,
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "error": "internal_error", "message": safe_err},
            )

    async def _dispatch_http(
        self,
        *,
        method: str,
        path: str,
        query_pairs: Sequence[tuple[str, str]],
        body: bytes,
    ) -> tuple[HTTPStatus, Mapping[str, Any]]:
        if path == "/api/v1/health":
            if method != "GET":
                raise _HttpRequestError(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")
            return (
                HTTPStatus.OK,
                {
                    "ok": True,
                    "protocol_version": DESKTOP_PROTOCOL_VERSION,
                    "boot_id": self._boot_id,
                    "event_seq": self._event_seq,
                },
            )

        if path == "/api/v1/state":
            if method != "GET":
                raise _HttpRequestError(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")
            snapshot = self._handlers.get_state_snapshot(self._boot_id, self._event_seq)
            return HTTPStatus.OK, snapshot.to_dict()

        if path == "/api/v1/chat/send":
            if method != "POST":
                raise _HttpRequestError(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")
            data = self._parse_json_object(body)
            raw_text = data.get("text")
            if not isinstance(raw_text, str):
                raise _HttpRequestError(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_text",
                    "text must be a non-empty string",
                )
            cleaned_text = raw_text.strip()
            if not cleaned_text:
                raise _HttpRequestError(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_text",
                    "text must not be empty",
                )
            if len(cleaned_text) > DESKTOP_MAX_CHAT_TEXT_CHARS:
                raise _HttpRequestError(
                    HTTPStatus.BAD_REQUEST,
                    "text_too_long",
                    f"text exceeds {DESKTOP_MAX_CHAT_TEXT_CHARS} characters",
                )
            result = await self._handlers.handle_chat_send(cleaned_text)
            payload = dict(
                sanitize_desktop_payload(
                    result,
                    max_str_chars=DESKTOP_MAX_CHAT_TEXT_CHARS,
                )
            )
            payload.setdefault("protocol_version", DESKTOP_PROTOCOL_VERSION)
            payload["boot_id"] = self._boot_id
            payload["event_seq"] = self._event_seq
            return HTTPStatus.OK, payload

        if path == "/api/v1/actions/feed":
            if method != "POST":
                raise _HttpRequestError(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")
            data = self._parse_json_object(body, allow_empty=True)
            raw_food = data.get("food_name")
            food_name: str | None = None
            if raw_food is not None:
                if not isinstance(raw_food, str):
                    raise _HttpRequestError(
                        HTTPStatus.BAD_REQUEST,
                        "invalid_food_name",
                        "food_name must be a string",
                    )
                trimmed = raw_food.strip()
                if len(trimmed) > _MAX_FOOD_NAME_CHARS:
                    raise _HttpRequestError(
                        HTTPStatus.BAD_REQUEST,
                        "invalid_food_name",
                        f"food_name exceeds {_MAX_FOOD_NAME_CHARS} characters",
                    )
                food_name = trimmed or None
            feed_res = await self._handlers.handle_feed(food_name)
            return HTTPStatus.OK, feed_res.to_dict()

        if path == "/api/v1/events/touch":
            if method != "POST":
                raise _HttpRequestError(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")
            data = self._parse_json_object(body)
            try:
                touch_event = DesktopTouchEvent.from_mapping(data)
            except ValueError as exc:
                raise _HttpRequestError(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_touch_event",
                    str(exc),
                ) from exc
            touch_res = await self._handlers.handle_touch(touch_event)
            return HTTPStatus.OK, sanitize_desktop_payload(touch_res)

        if path == "/api/v1/memory/pending":
            if method != "GET":
                raise _HttpRequestError(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")
            limit = _parse_query_limit(query_pairs)
            items = await self._handlers.handle_list_pending_memories(limit)
            return (
                HTTPStatus.OK,
                {
                    "items": [item.to_dict() for item in items],
                    "count": len(items),
                },
            )

        if path == "/api/v1/memory/approve":
            if method != "POST":
                raise _HttpRequestError(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")
            data = self._parse_json_object(body)
            cid = _strict_positive_int(data.get("candidate_id"), field_name="candidate_id")
            approve_res = await self._handlers.handle_approve_memory(cid)
            return HTTPStatus.OK, sanitize_desktop_payload(approve_res)

        if path == "/api/v1/memory/reject":
            if method != "POST":
                raise _HttpRequestError(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")
            data = self._parse_json_object(body)
            cid = _strict_positive_int(data.get("candidate_id"), field_name="candidate_id")
            reject_res = await self._handlers.handle_reject_memory(cid)
            return HTTPStatus.OK, sanitize_desktop_payload(reject_res)

        if path == "/api/v1/doctor/summary":
            if method != "GET":
                raise _HttpRequestError(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")
            summary = await self._handlers.handle_doctor_summary()
            return HTTPStatus.OK, summary.to_dict()

        raise _HttpRequestError(HTTPStatus.NOT_FOUND, "not_found", "endpoint not found")

    async def _flush_ws_protocol_locked(self, client: _WsClient) -> bool:
        """在持有 `client.protocol_lock` 时将 Sans-I/O 待发字节写入底层传输；EOF 返回 False。"""
        chunks = client.protocol.data_to_send()
        eof = False
        for chunk in chunks:
            if chunk == b"":
                eof = True
                continue
            client.writer.write(chunk)
        if chunks:
            await client.writer.drain()
        return not eof

    async def _handle_websocket(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        raw_handshake: bytes,
        leftover: bytes,
    ) -> None:
        if self._closed:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            return

        proto = ServerProtocol()
        proto.receive_data(raw_handshake)
        events = proto.events_received()
        ws_req = next((ev for ev in events if isinstance(ev, WsRequest)), None)
        if ws_req is None:
            resp = proto.reject(HTTPStatus.BAD_REQUEST, "invalid WebSocket handshake\n")
            proto.send_response(resp)
            for chunk in proto.data_to_send():
                if chunk:
                    writer.write(chunk)
            await writer.drain()
            writer.close()
            return

        if self._closed:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            return

        response = proto.accept(ws_req)
        proto.send_response(response)
        for chunk in proto.data_to_send():
            if chunk:
                writer.write(chunk)
        await writer.drain()

        if self._closed or proto.state is not WsState.OPEN:
            try:
                transport = writer.transport
                if transport is not None:
                    transport.abort()
                else:
                    writer.close()
            except Exception:
                pass
            return

        client_id = uuid.uuid4().hex[:12]
        client = _WsClient(
            client_id=client_id,
            protocol=proto,
            reader=reader,
            writer=writer,
        )
        self._ws_clients[client_id] = client

        client.writer_task = asyncio.create_task(self._ws_writer_loop(client))
        client.reader_task = asyncio.current_task()
        try:
            if leftover:
                async with client.protocol_lock:
                    client.protocol.receive_data(leftover)
                    for _frame in client.protocol.events_received():
                        pass
                    if not await self._flush_ws_protocol_locked(client):
                        return
            await self._ws_reader_loop(client)
        finally:
            self._ws_clients.pop(client_id, None)
            if client.writer_task is not None and not client.writer_task.done():
                client.writer_task.cancel()
                await asyncio.gather(client.writer_task, return_exceptions=True)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _ws_writer_loop(self, client: _WsClient) -> None:
        try:
            while True:
                item = await client.queue.get()
                async with client.protocol_lock:
                    if item is None:
                        if client.protocol.state is WsState.OPEN:
                            client.protocol.send_close(1001, "server_shutdown")
                            await self._flush_ws_protocol_locked(client)
                        return
                    if client.protocol.state is not WsState.OPEN:
                        return
                    client.protocol.send_text(item.encode("utf-8"))
                    if not await self._flush_ws_protocol_locked(client):
                        return
        except (asyncio.CancelledError, ConnectionError, OSError):
            return

    async def _ws_reader_loop(self, client: _WsClient) -> None:
        try:
            while True:
                async with client.protocol_lock:
                    if client.protocol.state not in (WsState.OPEN, WsState.CLOSING):
                        return
                data = await client.reader.read(_WS_READ_CHUNK_BYTES)
                async with client.protocol_lock:
                    if not data:
                        client.protocol.receive_eof()
                        await self._flush_ws_protocol_locked(client)
                        return
                    client.protocol.receive_data(data)
                    for event in client.protocol.events_received():
                        if isinstance(event, Frame):
                            # ServerProtocol 已自动为 PING 排队 PONG、为 CLOSE 排队回包；
                            # 客户端入站文本/二进制帧在单向推送通道上安全忽略。
                            pass
                    if not await self._flush_ws_protocol_locked(client):
                        return
        except (asyncio.CancelledError, ConnectionError, OSError):
            return
