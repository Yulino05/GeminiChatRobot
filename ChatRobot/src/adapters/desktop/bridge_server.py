"""独立桌面陪伴桥接单端口回环 HTTP + WebSocket 服务端（聚焦 HTTP 路由与发现文件生命周期）。

职责与边界：
- 仅允许绑定本机回环地址（`127.0.0.1` / `localhost`），启动前经 `validate_desktop_bridge_host`
  与 `parse_desktop_bridge_port` 执行 fail-fast 校验；
- 在同一回环端口同时承载 11 个 `/api/v1/*` HTTP/WS 端点（含只读 `GET /api/v1/trace/recent`）；
- RFC 6455 WS 协议帧、单调序号广播、64 队列背压与 64 KiB 降级委托 `adapters/desktop/ws_hub.py`；
- 原子写入发现文件（默认 `ChatRobot/runtime/desktop_bridge.json`），关闭时仅清理匹配当前
  `boot_id` 的发现文件；
- 唯一严格鉴权：所有 HTTP 与 WS 请求必须携带 `Authorization: Bearer <token>` 请求头（经
  `hmac.compare_digest` 校验），严禁任何 URL query 传 Token（出现 `token` 等查询参数即 401）；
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
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from adapters.desktop.dto import (
    DESKTOP_MAX_CHAT_TEXT_CHARS,
    DESKTOP_PROTOCOL_VERSION,
    DesktopDoctorSummary,
    DesktopFeedResult,
    DesktopMemoryCandidateView,
    DesktopStateSnapshot,
    DesktopTouchEvent,
    sanitize_desktop_payload,
    sanitize_desktop_text,
)
from adapters.desktop.http_codec import (
    HttpRequestError,
    format_http_json_response,
    parse_http_head,
    parse_json_object,
    parse_query_limit,
    read_http_body,
    read_http_head,
    strict_positive_int,
)
from adapters.desktop.ws_hub import DesktopWsHub, WsClient
from core.config_values import (
    DESKTOP_BRIDGE_HOST_DEFAULT,
    DESKTOP_BRIDGE_PORT_DEFAULT,
    DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_DEFAULT,
    TURN_TRACE_MAX_ITEMS_DEFAULT,
    TURN_TRACE_MAX_ITEMS_MAX,
    parse_desktop_bridge_port,
    validate_desktop_bridge_host,
)

logger = logging.getLogger("jiqimao.adapter.desktop.bridge")

_MAX_FOOD_NAME_CHARS: int = 64
_MAX_PENDING_LIMIT: int = 20

_FORBIDDEN_AUTH_QUERY_KEYS: frozenset[str] = frozenset(
    {"token", "access_token", "auth_token", "bearer"}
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
    handle_get_turn_traces: Callable[[int], Awaitable[Mapping[str, Any]]] | None = None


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
        self._boot_id: str = str(boot_id or uuid.uuid4())
        self._token: str = str(token or secrets.token_urlsafe(32))
        self._started_at: int = 0
        self._bound_port: int = 0
        self._server: asyncio.Server | None = None
        self._ws_hub: DesktopWsHub = DesktopWsHub(
            boot_id=self._boot_id,
            state_push_min_interval_seconds=state_push_min_interval_seconds,
        )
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
        return self._ws_hub.event_seq

    @property
    def is_running(self) -> bool:
        return self._started and not self._closed and self._server is not None

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def ws_client_count(self) -> int:
        return self._ws_hub.client_count

    @property
    def ws_hub(self) -> DesktopWsHub:
        return self._ws_hub

    @property
    def _ws_clients(self) -> dict[str, WsClient]:
        """测试兼容视图：暴露 WS Hub 当前已连接客户端字典。"""
        return self._ws_hub.clients

    def update_state_push_min_interval(self, interval_seconds: float) -> None:
        self._ws_hub.update_state_push_min_interval(interval_seconds)

    async def start(self) -> None:
        """校验回环地址、绑定端口并原子写入发现文件（幂等）。"""
        if self._closed:
            raise RuntimeError("DesktopBridgeServer 已关闭，无法重复启动")
        if self._started:
            return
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
        """委托 `DesktopWsHub` 向所有已连接 WS 客户端广播单调递增事件。"""
        return self._ws_hub.broadcast_event(event_type, payload)

    def broadcast_state_updated(
        self,
        payload: Mapping[str, Any] | None = None,
        *,
        force: bool = False,
    ) -> int | None:
        """委托 `DesktopWsHub` 按节流间隔推送 `state_updated`。"""
        return self._ws_hub.broadcast_state_updated(payload, force=force)

    async def shutdown(self) -> None:
        """幂等关闭：优雅停机 WS Hub、监听套接字、在途 HTTP 句柄并清理归属发现文件。"""
        if self._closed:
            return
        self._closed = True

        await self._ws_hub.shutdown()

        server = self._server
        self._server = None
        if server is not None:
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                pass

        if self._active_http_tasks:
            for task in list(self._active_http_tasks):
                if not task.done():
                    task.cancel()
            await asyncio.gather(*list(self._active_http_tasks), return_exceptions=True)
            self._active_http_tasks.clear()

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

    def _authenticate_request(
        self,
        query_pairs: Sequence[tuple[str, str]],
        headers: Mapping[str, str],
    ) -> None:
        """唯一严格鉴权：禁止 URL query 传 Token，强制 `Authorization: Bearer <token>`。"""
        for key, _ in query_pairs:
            if key.strip().lower() in _FORBIDDEN_AUTH_QUERY_KEYS:
                raise HttpRequestError(
                    HTTPStatus.UNAUTHORIZED,
                    "query_token_forbidden",
                    "token query parameter is forbidden; use Authorization Bearer header",
                )
        auth_header = headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            raise HttpRequestError(
                HTTPStatus.UNAUTHORIZED,
                "unauthorized",
                "missing or invalid Authorization Bearer header",
            )
        provided = auth_header[len("Bearer ") :]
        if not provided or not hmac.compare_digest(provided, self._token):
            raise HttpRequestError(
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
            writer.write(format_http_json_response(status, payload, extra_headers=extra_headers))
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_head = await read_http_head(reader)
            if raw_head is None:
                writer.close()
                return
            method, target, headers, leftover = parse_http_head(raw_head)
            parsed_url = urlsplit(target)
            path = parsed_url.path or "/"
            query_pairs = parse_qsl(parsed_url.query, keep_blank_values=True)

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
                    raise HttpRequestError(
                        HTTPStatus.METHOD_NOT_ALLOWED,
                        "method_not_allowed",
                        "GET is required for /api/v1/events",
                    )
                if not is_ws_upgrade:
                    raise HttpRequestError(
                        HTTPStatus.UPGRADE_REQUIRED,
                        "upgrade_required",
                        "WebSocket upgrade is required for /api/v1/events",
                    )
                sep_idx = raw_head.find(b"\r\n\r\n")
                raw_handshake = raw_head[: sep_idx + 4]
                await self._ws_hub.handle_websocket(reader, writer, raw_handshake, leftover)
                return

            body = await read_http_body(reader, headers, leftover)
            status, response_payload = await self._dispatch_http(
                method=method,
                path=path,
                query_pairs=query_pairs,
                body=body,
            )
            await self._send_http_json(writer, status, response_payload)
        except HttpRequestError as exc:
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

    @staticmethod
    def _require_method(method: str, expected: str) -> None:
        if method != expected:
            raise HttpRequestError(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")

    async def _handle_chat_send_route(self, body: bytes) -> tuple[HTTPStatus, Mapping[str, Any]]:
        data = parse_json_object(body)
        raw_text = data.get("text")
        if not isinstance(raw_text, str):
            raise HttpRequestError(
                HTTPStatus.BAD_REQUEST, "invalid_text", "text must be a non-empty string"
            )
        cleaned_text = raw_text.strip()
        if not cleaned_text:
            raise HttpRequestError(HTTPStatus.BAD_REQUEST, "invalid_text", "text must not be empty")
        if len(cleaned_text) > DESKTOP_MAX_CHAT_TEXT_CHARS:
            raise HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "text_too_long",
                f"text exceeds {DESKTOP_MAX_CHAT_TEXT_CHARS} characters",
            )
        result = await self._handlers.handle_chat_send(cleaned_text)
        payload = dict(sanitize_desktop_payload(result, max_str_chars=DESKTOP_MAX_CHAT_TEXT_CHARS))
        payload.setdefault("protocol_version", DESKTOP_PROTOCOL_VERSION)
        payload["boot_id"] = self._boot_id
        payload["event_seq"] = self.event_seq
        return HTTPStatus.OK, payload

    async def _handle_feed_route(self, body: bytes) -> tuple[HTTPStatus, Mapping[str, Any]]:
        data = parse_json_object(body, allow_empty=True)
        raw_food = data.get("food_name")
        food_name: str | None = None
        if raw_food is not None:
            if not isinstance(raw_food, str):
                raise HttpRequestError(
                    HTTPStatus.BAD_REQUEST, "invalid_food_name", "food_name must be a string"
                )
            trimmed = raw_food.strip()
            if len(trimmed) > _MAX_FOOD_NAME_CHARS:
                raise HttpRequestError(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_food_name",
                    f"food_name exceeds {_MAX_FOOD_NAME_CHARS} characters",
                )
            food_name = trimmed or None
        feed_res = await self._handlers.handle_feed(food_name)
        return HTTPStatus.OK, feed_res.to_dict()

    async def _handle_trace_recent_route(
        self, query_pairs: Sequence[tuple[str, str]]
    ) -> tuple[HTTPStatus, Mapping[str, Any]]:
        limit = parse_query_limit(
            query_pairs,
            default=TURN_TRACE_MAX_ITEMS_DEFAULT,
            max_value=TURN_TRACE_MAX_ITEMS_MAX,
        )
        handler = self._handlers.handle_get_turn_traces
        if handler is None:
            return HTTPStatus.OK, {"enabled": False, "items": []}
        raw_payload = await handler(limit)
        enabled = (
            bool(raw_payload.get("enabled", False)) if isinstance(raw_payload, Mapping) else False
        )
        if not enabled:
            return HTTPStatus.OK, {"enabled": False, "items": []}
        raw_items = raw_payload.get("items", ()) if isinstance(raw_payload, Mapping) else ()
        safe_items = (
            sanitize_desktop_payload(list(raw_items)) if isinstance(raw_items, Sequence) else []
        )
        return HTTPStatus.OK, {"enabled": True, "items": safe_items}

    async def _dispatch_http(
        self,
        *,
        method: str,
        path: str,
        query_pairs: Sequence[tuple[str, str]],
        body: bytes,
    ) -> tuple[HTTPStatus, Mapping[str, Any]]:
        if path == "/api/v1/health":
            self._require_method(method, "GET")
            return (
                HTTPStatus.OK,
                {
                    "ok": True,
                    "protocol_version": DESKTOP_PROTOCOL_VERSION,
                    "boot_id": self._boot_id,
                    "event_seq": self.event_seq,
                },
            )

        if path == "/api/v1/state":
            self._require_method(method, "GET")
            snapshot = self._handlers.get_state_snapshot(self._boot_id, self.event_seq)
            return HTTPStatus.OK, snapshot.to_dict()

        if path == "/api/v1/chat/send":
            self._require_method(method, "POST")
            return await self._handle_chat_send_route(body)

        if path == "/api/v1/actions/feed":
            self._require_method(method, "POST")
            return await self._handle_feed_route(body)

        if path == "/api/v1/events/touch":
            self._require_method(method, "POST")
            data = parse_json_object(body)
            try:
                touch_event = DesktopTouchEvent.from_mapping(data)
            except ValueError as exc:
                raise HttpRequestError(
                    HTTPStatus.BAD_REQUEST, "invalid_touch_event", str(exc)
                ) from exc
            touch_res = await self._handlers.handle_touch(touch_event)
            return HTTPStatus.OK, sanitize_desktop_payload(touch_res)

        if path == "/api/v1/memory/pending":
            self._require_method(method, "GET")
            limit = parse_query_limit(
                query_pairs, default=_MAX_PENDING_LIMIT, max_value=_MAX_PENDING_LIMIT
            )
            items = await self._handlers.handle_list_pending_memories(limit)
            return HTTPStatus.OK, {"items": [item.to_dict() for item in items], "count": len(items)}

        if path == "/api/v1/memory/approve":
            self._require_method(method, "POST")
            data = parse_json_object(body)
            cid = strict_positive_int(data.get("candidate_id"), field_name="candidate_id")
            approve_res = await self._handlers.handle_approve_memory(cid)
            return HTTPStatus.OK, sanitize_desktop_payload(approve_res)

        if path == "/api/v1/memory/reject":
            self._require_method(method, "POST")
            data = parse_json_object(body)
            cid = strict_positive_int(data.get("candidate_id"), field_name="candidate_id")
            reject_res = await self._handlers.handle_reject_memory(cid)
            return HTTPStatus.OK, sanitize_desktop_payload(reject_res)

        if path == "/api/v1/doctor/summary":
            self._require_method(method, "GET")
            summary = await self._handlers.handle_doctor_summary()
            return HTTPStatus.OK, summary.to_dict()

        if path == "/api/v1/trace/recent":
            self._require_method(method, "GET")
            return await self._handle_trace_recent_route(query_pairs)

        raise HttpRequestError(HTTPStatus.NOT_FOUND, "not_found", "endpoint not found")


__all__ = [
    "DesktopBridgeHandlers",
    "DesktopBridgeServer",
]
