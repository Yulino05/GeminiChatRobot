"""桌面陪伴桥接 RFC 6455 WebSocket 推送中枢（零 `core.brain` 耦合）。

职责与边界：
- 托管已鉴权 WS 客户端的 Sans-I/O `websockets.server.ServerProtocol` 握手、帧读写与 PING/PONG；
- 维护进程内单调递增 `(boot_id, event_seq)` 事件序号与 `state_updated` 节流窗口；
- 执行单客户端有界队列 `maxlen=64` 背压（满队即刻断开慢客户端，绝不阻塞主循环或健康客户端）；
- 执行单帧 UTF-8 硬上限 `64 KiB`（超限自动降级为轻量 `state_updated(invalidated=True)` 事件）；
- 对 `turn_traced` 事件强制施加 4 字段白名单过滤（`trace_id` / `session_kind` / `send_outcome` / `total_ms`）；
- 幂等关闭：推送 `shutdown` 事件、限时冲刷关闭帧并清理所有传输任务。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any

from websockets.frames import Frame
from websockets.http11 import Request as WsRequest
from websockets.protocol import State as WsState
from websockets.server import ServerProtocol

from adapters.desktop.dto import (
    DESKTOP_MAX_CHAT_TEXT_CHARS,
    DESKTOP_MAX_WS_PAYLOAD_BYTES,
    DESKTOP_PROTOCOL_VERSION,
    DESKTOP_WS_CLIENT_QUEUE_MAXLEN,
    sanitize_desktop_payload,
)
from core.pipeline.turn_trace import TURN_TRACE_WS_SUMMARY_KEYS

logger = logging.getLogger("jiqimao.adapter.desktop.ws_hub")

_WS_READ_CHUNK_BYTES: int = 16 * 1024
_WS_SHUTDOWN_FLUSH_TIMEOUT_SECONDS: float = 0.5

VALID_WS_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "state_updated",
        "chat_reply",
        "chat_bubble",
        "affect_changed",
        "pending_memory_changed",
        "background_activity",
        "turn_traced",
        "shutdown",
    }
)


@dataclass
class WsClient:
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


def _filter_turn_traced_summary(payload: Mapping[str, Any]) -> dict[str, Any]:
    """强约束 `turn_traced` 推送载荷仅包含 4 个白名单摘要字段。"""
    return {k: payload[k] for k in TURN_TRACE_WS_SUMMARY_KEYS if k in payload}


class DesktopWsHub:
    """桌面桥接单向推送 WebSocket Hub：管理序号、广播、背压、帧上限与连接生命周期。"""

    def __init__(
        self,
        *,
        boot_id: str,
        state_push_min_interval_seconds: float,
    ) -> None:
        self._boot_id: str = str(boot_id)
        self._state_push_min_interval_seconds: float = max(
            0.0, float(state_push_min_interval_seconds)
        )
        self._event_seq: int = 0
        self._last_state_push_mono: float = 0.0
        self._clients: dict[str, WsClient] = {}
        self._closed: bool = False

    @property
    def boot_id(self) -> str:
        return self._boot_id

    @property
    def event_seq(self) -> int:
        return self._event_seq

    @property
    def client_count(self) -> int:
        return len(self._clients)

    @property
    def clients(self) -> dict[str, WsClient]:
        return self._clients

    @property
    def is_closed(self) -> bool:
        return self._closed

    def update_state_push_min_interval(self, interval_seconds: float) -> None:
        self._state_push_min_interval_seconds = max(0.0, float(interval_seconds))

    def broadcast_event(
        self,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
    ) -> int:
        """向所有已连接 WS 客户端广播单调递增事件（遵守 64KiB 上限与满队断慢客户端）。"""
        if event_type not in VALID_WS_EVENT_TYPES:
            raise ValueError(f"unsupported desktop ws event type: {event_type!r}")
        self._event_seq += 1
        seq = self._event_seq
        ts = int(time.time())
        raw_payload: dict[str, Any] = dict(payload) if isinstance(payload, Mapping) else {}
        if event_type == "turn_traced":
            raw_payload = _filter_turn_traced_summary(raw_payload)
        clean_payload = sanitize_desktop_payload(
            raw_payload,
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

        if not self._clients:
            return seq

        slow_clients: list[WsClient] = []
        for client in list(self._clients.values()):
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

    def _evict_slow_client(self, client: WsClient) -> None:
        self._clients.pop(client.client_id, None)
        if not client.dropped:
            logger.warning(
                "桌面 WS 慢客户端发送队列已满 (maxlen=%d)，已主动断开以避免阻塞主循环 (client=%s)",
                DESKTOP_WS_CLIENT_QUEUE_MAXLEN,
                client.client_id,
            )
        client.force_close_transport()

    async def shutdown(self) -> None:
        """幂等关闭：推送 shutdown 事件、限时冲刷发送队列并中止全部连接任务。"""
        if self._closed:
            return
        self._closed = True
        clients = list(self._clients.values())
        if not clients:
            return
        self.broadcast_event("shutdown", {"reason": "server_shutdown"})
        for client in clients:
            if not client.dropped:
                try:
                    client.queue.put_nowait(None)
                except asyncio.QueueFull:
                    client.force_close_transport()
        writer_tasks = [
            client.writer_task
            for client in clients
            if client.writer_task is not None and not client.writer_task.done()
        ]
        if writer_tasks:
            _, pending = await asyncio.wait(
                writer_tasks, timeout=_WS_SHUTDOWN_FLUSH_TIMEOUT_SECONDS
            )
            for task in pending:
                task.cancel()
        for client in clients:
            self._clients.pop(client.client_id, None)
            client.force_close_transport()
        all_ws_tasks = [
            task
            for client in clients
            for task in (client.writer_task, client.reader_task)
            if task is not None
        ]
        if all_ws_tasks:
            await asyncio.gather(*all_ws_tasks, return_exceptions=True)

    @staticmethod
    async def _flush_ws_protocol_locked(client: WsClient) -> bool:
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

    async def handle_websocket(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        raw_handshake: bytes,
        leftover: bytes,
    ) -> None:
        if self._closed:
            await _close_writer_quietly(writer)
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
            await _close_writer_quietly(writer)
            return

        response = proto.accept(ws_req)
        proto.send_response(response)
        for chunk in proto.data_to_send():
            if chunk:
                writer.write(chunk)
        await writer.drain()

        if self._closed or proto.state is not WsState.OPEN:
            _abort_or_close_writer(writer)
            return

        client_id = uuid.uuid4().hex[:12]
        client = WsClient(
            client_id=client_id,
            protocol=proto,
            reader=reader,
            writer=writer,
        )
        self._clients[client_id] = client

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
            self._clients.pop(client_id, None)
            if client.writer_task is not None and not client.writer_task.done():
                client.writer_task.cancel()
                await asyncio.gather(client.writer_task, return_exceptions=True)
            await _close_writer_quietly(writer)

    async def _ws_writer_loop(self, client: WsClient) -> None:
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

    async def _ws_reader_loop(self, client: WsClient) -> None:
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


async def _close_writer_quietly(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:
        pass


def _abort_or_close_writer(writer: asyncio.StreamWriter) -> None:
    try:
        transport = writer.transport
        if transport is not None:
            transport.abort()
        else:
            writer.close()
    except Exception:
        pass


__all__ = [
    "VALID_WS_EVENT_TYPES",
    "DesktopWsHub",
    "WsClient",
]
