"""Legacy QQ NapCat OneBot v11 adapter kept for rollback compatibility.

This module preserves the pre-modular runtime and its private test-visible
state.  New assembly must go through ``adapters.qq.factory``.  Keep the file
until the compatibility observation cycle and manual rollback approval finish.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import websockets

from adapters.base import AdapterCapabilities, PlatformAdapter
from adapters.napcat_parser import (
    parse_group_message_event,
    parse_private_message_event,
    parse_segments,
)
from core.brain import BotBrain
from core.config import Settings
from core.identifiers import (
    ExternalMessageId,
    ExternalMessageIdInput,
    SessionId,
    UserId,
    extract_raw_id,
    normalize_external_message_id,
)
from core.media import encode_file_to_base64

logger = logging.getLogger("jiqimao.adapter.napcat")

# === NapCat WebSocket 连接与重连常数 ===
# WebSocket 心跳保活发送间隔（秒）
_WS_PING_INTERVAL_SECONDS: int = 20
# WebSocket 心跳等待 Pong 响应的超时时间（秒）
_WS_PING_TIMEOUT_SECONDS: int = 20
# 单帧 WebSocket 允许接收的最大负载体积（16 MB，避免大图事件被截断）
_WS_MAX_MESSAGE_BYTES: int = 16 * 1024 * 1024
# 调用 NapCat OneBot API 等待回执的默认超时时间（秒）
_DEFAULT_API_TIMEOUT_SECONDS: float = 15.0
# WebSocket 断线后的初始重连退避时间（秒）
_RECONNECT_INITIAL_BACKOFF_SECONDS: float = 2.0
# WebSocket 断线指数退避重连的最大等待上限（秒）
_RECONNECT_MAX_BACKOFF_SECONDS: float = 30.0


class NapCatAdapter(PlatformAdapter):
    """Legacy QQ NapCat adapter retained behind the historical import path."""

    platform_name = "qq"
    capabilities = AdapterCapabilities(
        supports_proactive=True,
        proactive_window_hours=None,
        supports_markdown=False,
        is_public_channel=False,
    )

    def __init__(self, cfg: Settings, brain: BotBrain) -> None:
        self.cfg = cfg
        self.brain = brain
        self._ws: Any = None
        self._pending_echoes: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._dispatch_tasks: set[asyncio.Task[Any]] = set()
        self._stop_event = asyncio.Event()
        self._connected_event = asyncio.Event()
        self.brain.register_adapter(self)

    async def wait_until_connected(self, timeout: float = 15.0) -> bool:
        """等待 NapCat WebSocket 建立连接；超时或收到停止信号时返回 False。"""
        if self._connected_event.is_set():
            return True
        if self._stop_event.is_set():
            return False
        connected_task = asyncio.create_task(self._connected_event.wait())
        stop_task = asyncio.create_task(self._stop_event.wait())
        try:
            done, pending = await asyncio.wait(
                {connected_task, stop_task},
                timeout=max(0.0, float(timeout)),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            return connected_task in done and self._connected_event.is_set()
        except asyncio.CancelledError:
            connected_task.cancel()
            stop_task.cancel()
            await asyncio.gather(connected_task, stop_task, return_exceptions=True)
            raise

    @property
    def is_stopped(self) -> bool:
        """Return whether the legacy adapter has stopped accepting events."""

        return self._stop_event.is_set()

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._dispatch_tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._dispatch_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.exception("NapCat 事件处理异常: %s", exc)

    def _build_ws_connect_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "ping_interval": _WS_PING_INTERVAL_SECONDS,
            "ping_timeout": _WS_PING_TIMEOUT_SECONDS,
            "max_size": _WS_MAX_MESSAGE_BYTES,
        }
        if self.cfg.napcat_access_token:
            headers = {"Authorization": f"Bearer {self.cfg.napcat_access_token}"}
            sig_params = inspect.signature(websockets.connect).parameters
            if "additional_headers" in sig_params:
                kwargs["additional_headers"] = headers
            elif "extra_headers" in sig_params:
                kwargs["extra_headers"] = headers
        return kwargs

    async def call_api(
        self,
        action: str,
        params: dict[str, Any],
        timeout: float = _DEFAULT_API_TIMEOUT_SECONDS,
    ) -> dict[str, Any] | None:
        """通过 OneBot v11 WebSocket 调用 NapCat API 并等待回执。"""
        if self._ws is None:
            logger.warning("WebSocket 未连接，无法调用 API: %s", action)
            return None

        echo = uuid.uuid4().hex
        payload = {"action": action, "params": params, "echo": echo}
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_echoes[echo] = future

        try:
            await self._ws.send(json.dumps(payload, ensure_ascii=False))
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            logger.warning("调用 NapCat API 超时: %s", action)
            return None
        except Exception as exc:
            logger.warning("调用 NapCat API 失败 (%s): %s", action, exc)
            return None
        finally:
            self._pending_echoes.pop(echo, None)

    async def send_text(
        self,
        *,
        target_id: str | int,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        raw_target_str = extract_raw_id(target_id)
        onebot_target: int | str = int(raw_target_str) if raw_target_str.isdigit() else raw_target_str

        segments: list[dict[str, Any]] = []
        if reply_message_id is not None:
            segments.append({"type": "reply", "data": {"id": str(reply_message_id)}})
        segments.append({"type": "text", "data": {"text": text}})

        action = "send_private_msg" if is_private else "send_group_msg"
        id_key = "user_id" if is_private else "group_id"
        resp = await self.call_api(action, {id_key: onebot_target, "message": segments})
        if resp and resp.get("status") == "ok":
            data = resp.get("data") or {}
            msg_id = data.get("message_id")
            return normalize_external_message_id(msg_id)
        logger.warning(
            "发送%s消息失败 (%s=%s): %s",
            "私聊" if is_private else "群",
            id_key,
            onebot_target,
            resp,
        )
        return None

    async def send_image(
        self,
        *,
        target_id: str | int,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId | int] = (),
    ) -> ExternalMessageId | None:
        try:
            b64 = await asyncio.to_thread(encode_file_to_base64, image_path)
        except OSError as exc:
            logger.warning("读取表情包失败 (%s): %s", image_path, exc)
            return None

        raw_target_str = extract_raw_id(target_id)
        onebot_target: int | str = int(raw_target_str) if raw_target_str.isdigit() else raw_target_str

        segments: list[dict[str, Any]] = []
        if not is_private and at_user_ids:
            for uid in at_user_ids:
                segments.append({"type": "at", "data": {"qq": extract_raw_id(uid)}})
            segments.append({"type": "text", "data": {"text": " "}})
        segments.append({"type": "image", "data": {"file": f"base64://{b64}"}})

        action = "send_private_msg" if is_private else "send_group_msg"
        id_key = "user_id" if is_private else "group_id"
        resp = await self.call_api(action, {id_key: onebot_target, "message": segments})
        if resp and resp.get("status") == "ok":
            data = resp.get("data") or {}
            msg_id = data.get("message_id")
            return normalize_external_message_id(msg_id)
        logger.warning(
            "发送%s表情包失败 (%s=%s, file=%s): %s",
            "私聊" if is_private else "群",
            id_key,
            onebot_target,
            image_path.name,
            resp,
        )
        return None

    async def fetch_quoted_message(
        self,
        *,
        session_id: SessionId,
        reply_message_id: ExternalMessageIdInput,
        self_id: UserId | int,
    ) -> tuple[str, list[str]]:
        normalized_reply_id = normalize_external_message_id(reply_message_id)
        if normalized_reply_id is None:
            return "", []
        resp = await self.call_api("get_msg", {"message_id": normalized_reply_id})
        if not resp or resp.get("status") != "ok":
            return "", []
        raw_self = extract_raw_id(self_id)
        self_qq = int(raw_self) if raw_self.isdigit() else 0
        data = resp.get("data") or {}
        sender = data.get("sender") or {}
        q_nick = str(sender.get("card") or sender.get("nickname") or "对方")
        _, q_display, q_imgs, _, _, _ = parse_segments(
            data.get("message"),
            self_id=self_qq,
            raw_message=str(data.get("raw_message", "")),
        )
        return (f"{q_nick}: {q_display}" if q_display else ""), q_imgs

    async def _handle_ws_payload(self, raw_message: str) -> None:
        try:
            data = json.loads(raw_message)
        except json.JSONDecodeError:
            logger.warning("收到非 JSON 消息: %s", raw_message[:120])
            return

        echo = data.get("echo")
        if echo and echo in self._pending_echoes:
            future = self._pending_echoes[echo]
            if not future.done():
                future.set_result(data)
            return

        post_type = data.get("post_type")
        if post_type == "meta_event":
            if data.get("meta_event_type") == "lifecycle" and data.get("sub_type") == "connect":
                logger.info("NapCat OneBot v11 握手成功，机器人 QQ=%s", data.get("self_id"))
                logger.info(
                    "%s 上岗啦喵~ 当前版本：%s",
                    self.cfg.bot_name,
                    self.brain.changelog.get_current_version_label(),
                )
            return

        if post_type == "message":
            msg_type = data.get("message_type")
            if msg_type == "group":
                incoming = parse_group_message_event(data).to_incoming()
                self._spawn(self.brain.handle_incoming(incoming, self))
            elif msg_type == "private":
                incoming = parse_private_message_event(data).to_incoming()
                self._spawn(self.brain.handle_incoming(incoming, self))

    async def run_forever(self) -> None:
        backoff = _RECONNECT_INITIAL_BACKOFF_SECONDS
        connect_kwargs = self._build_ws_connect_kwargs()

        while not self._stop_event.is_set():
            try:
                logger.info("正在连接 NapCat WebSocket: %s", self.cfg.napcat_ws_url)
                async with websockets.connect(self.cfg.napcat_ws_url, **connect_kwargs) as ws:
                    self._ws = ws
                    self._connected_event.set()
                    backoff = _RECONNECT_INITIAL_BACKOFF_SECONDS
                    logger.info("已连接到 NapCat")
                    async for raw in ws:
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8", errors="ignore")
                        await self._handle_ws_payload(raw)
            except asyncio.CancelledError:
                self._connected_event.clear()
                self._ws = None
                for fut in list(self._pending_echoes.values()):
                    if not fut.done():
                        fut.cancel()
                self._pending_echoes.clear()
                break
            except Exception as exc:
                logger.warning("与 NapCat 的连接断开 (%s)，%.0f 秒后重连...", exc, backoff)
                self._connected_event.clear()
                self._ws = None
                for fut in list(self._pending_echoes.values()):
                    if not fut.done():
                        fut.set_exception(ConnectionError("WebSocket disconnected"))
                self._pending_echoes.clear()
                if self._stop_event.is_set():
                    break
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _RECONNECT_MAX_BACKOFF_SECONDS)
            else:
                self._connected_event.clear()
                self._ws = None
                for fut in list(self._pending_echoes.values()):
                    if not fut.done():
                        fut.set_exception(ConnectionError("WebSocket disconnected"))
                self._pending_echoes.clear()
                if self._stop_event.is_set():
                    break
                logger.warning("NapCat WebSocket 正常关闭，%.0f 秒后重连...", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _RECONNECT_MAX_BACKOFF_SECONDS)

    async def close(self) -> None:
        self._stop_event.set()
        self._connected_event.clear()
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception as exc:
                logger.debug("关闭 NapCat WebSocket 失败: %s", exc)
        self._ws = None
        for fut in list(self._pending_echoes.values()):
            if not fut.done():
                fut.cancel()
        self._pending_echoes.clear()
        for task in list(self._dispatch_tasks):
            task.cancel()
        if self._dispatch_tasks:
            await asyncio.gather(*self._dispatch_tasks, return_exceptions=True)
        self._ws = None
