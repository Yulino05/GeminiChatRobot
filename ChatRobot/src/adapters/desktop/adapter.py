"""独立桌面陪伴适配器（严格遵守 `ChannelAdapter` 与窄端口隔离，严禁导入 `core.brain`）。

职责与边界：
- 仅依赖 `core.protocol.DesktopBridgePorts` 与 `adapters.desktop.dto`，零 `core.brain` 耦合；
- 在 `__init__` 末尾立即调用 `host.register_adapter(self)` 完成外设注册；
- 宿主内嵌 `DesktopBridgeServer`（仅 `127.0.0.1` Bearer 鉴权单端口 HTTP + WS）；
- 桌宠私聊经 `host.handle_incoming()` 复走标准主人私聊链路与 `SendOutcome(SENT/FAILED/UNCONFIRMED)`
  发送三态；通过 `asyncio.Lock` 串行化并发 `/chat/send`，确定性捕获本轮气泡并广播 WS 事件；
- 桌宠客户端断开或全部离线绝不抛异常或停止主进程；
- `doctor` 摘要带短 TTL 内存缓存（默认 30s），避免高频刷盘/重复检查。
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.desktop.bridge_server import DesktopBridgeHandlers, DesktopBridgeServer
from adapters.desktop.dto import (
    DESKTOP_MAX_CHAT_TEXT_CHARS,
    DesktopAffectView,
    DesktopDoctorSummary,
    DesktopFeedResult,
    DesktopMemoryCandidateView,
    DesktopStateSnapshot,
    DesktopTouchEvent,
    derive_desktop_micro_state,
    sanitize_desktop_payload,
    sanitize_desktop_text,
)
from core.config_values import DesktopBridgeConfig
from core.identifiers import (
    DESKTOP_OWNER_SESSION_ID,
    DESKTOP_OWNER_USER_ID,
    DESKTOP_PLATFORM,
    DESKTOP_SELF_USER_ID,
    ExternalMessageId,
    ExternalMessageIdInput,
    UserId,
)
from core.pipeline.turn_trace import (
    TURN_TRACE_WS_SUMMARY_KEYS,
    TurnTraceRecorder,
)
from core.protocol import (
    AdapterCapabilities,
    DesktopBridgePorts,
    IncomingMessage,
    PlatformAdapter,
    SendOutcome,
    SendStatus,
)

logger = logging.getLogger("jiqimao.adapter.desktop")

_DEFAULT_DOCTOR_CACHE_TTL_SECONDS: float = 30.0


def _pick_first_not_none(*values: Any, default: Any) -> Any:
    """按顺序返回首个非 None 值，避免将合法的 `0.0` / `0` / `False` 误判为缺失。"""
    for val in values:
        if val is not None:
            return val
    return default


@dataclass
class _ChatTurnCapture:
    """单轮 `/api/v1/chat/send` 气泡与发送三态捕获上下文（按 ContextVar 隔离并发任务）。"""

    adapter_id: int
    bubbles: list[str] = field(default_factory=list)
    message_ids: list[str] = field(default_factory=list)
    statuses: list[SendStatus] = field(default_factory=list)


_ACTIVE_TURN_CAPTURE: contextvars.ContextVar[_ChatTurnCapture | None] = contextvars.ContextVar(
    "_muai_desktop_turn_capture",
    default=None,
)


class DesktopAdapter(PlatformAdapter):
    """桌面陪伴外设适配器：承接本机回环 HTTP/WS 桥接并与核心大脑窄端口解耦通信。"""

    platform_name: str = DESKTOP_PLATFORM
    capabilities: AdapterCapabilities = AdapterCapabilities(
        supports_proactive=False,
        supports_markdown=False,
        is_public_channel=False,
    )

    def __init__(
        self,
        host: DesktopBridgePorts,
        *,
        config: DesktopBridgeConfig,
        runtime_dir: Path,
        discovery_path: Path | None = None,
        doctor_cache_ttl_seconds: float = _DEFAULT_DOCTOR_CACHE_TTL_SECONDS,
        bot_name: str = "暮暮",
        owner_nickname: str = "主人",
        boot_id: str | None = None,
        token: str | None = None,
        turn_trace_recorder: TurnTraceRecorder | None = None,
    ) -> None:
        self._host: DesktopBridgePorts = host
        self._config: DesktopBridgeConfig = config
        self._runtime_dir: Path = Path(runtime_dir)
        self._discovery_path: Path = (
            Path(discovery_path)
            if discovery_path is not None
            else (self._runtime_dir / "desktop_bridge.json")
        )
        self._doctor_cache_ttl_seconds: float = max(0.0, float(doctor_cache_ttl_seconds))
        self._doctor_cache: DesktopDoctorSummary | None = None
        self._doctor_cache_mono: float = 0.0
        self._bot_name: str = sanitize_desktop_text(bot_name, max_chars=48) or "暮暮"
        self._owner_nickname: str = sanitize_desktop_text(owner_nickname, max_chars=48) or "主人"

        self._msg_seq: int = 0
        self._chat_lock: asyncio.Lock = asyncio.Lock()
        self._background_activity: str = "none"
        self._last_affect_signature: tuple[tuple[str, str, str], ...] | None = None
        self._stop_event: asyncio.Event = asyncio.Event()
        self._closed: bool = False
        self._loop: asyncio.AbstractEventLoop | None = None
        resolved_recorder = turn_trace_recorder
        if resolved_recorder is None:
            candidate = getattr(host, "turn_trace_recorder", None)
            if isinstance(candidate, TurnTraceRecorder):
                resolved_recorder = candidate
        self._turn_trace_recorder: TurnTraceRecorder | None = resolved_recorder
        self._trace_summary_callback = self._on_turn_trace_summary
        self._trace_listener_registered: bool = False

        handlers = DesktopBridgeHandlers(
            get_state_snapshot=self._build_state_snapshot,
            handle_chat_send=self._handle_chat_send,
            handle_feed=self._handle_feed,
            handle_touch=self._handle_touch,
            handle_list_pending_memories=self._handle_list_pending_memories,
            handle_approve_memory=self._handle_approve_memory,
            handle_reject_memory=self._handle_reject_memory,
            handle_doctor_summary=self._handle_doctor_summary,
            handle_get_turn_traces=self._handle_get_turn_traces,
        )
        self._server = DesktopBridgeServer(
            host=config.host,
            port=config.port,
            discovery_path=self._discovery_path,
            handlers=handlers,
            state_push_min_interval_seconds=config.state_push_min_interval_seconds,
            boot_id=boot_id,
            token=token,
        )
        if self._turn_trace_recorder is not None:
            self._turn_trace_recorder.add_summary_listener(self._trace_summary_callback)
            self._trace_listener_registered = True
        # 硬红线：新适配器必须在 __init__ 末尾立即向核心宿主注册自身
        self._host.register_adapter(self)

    @property
    def bridge_server(self) -> DesktopBridgeServer:
        return self._server

    @property
    def bound_port(self) -> int:
        return self._server.port

    @property
    def boot_id(self) -> str:
        return self._server.boot_id

    @property
    def auth_token(self) -> str:
        return self._server.token

    @property
    def discovery_path(self) -> Path:
        return self._server.discovery_path

    @property
    def is_running(self) -> bool:
        return self._server.is_running

    def _next_message_id(self) -> ExternalMessageId:
        self._msg_seq += 1
        return f"desktop:msg:{self._msg_seq}"

    async def start(self) -> None:
        """启动本机回环桥接服务端（幂等）。"""
        if self._closed:
            return
        self._loop = asyncio.get_running_loop()
        await self._server.start()

    async def run_forever(self) -> None:
        """启动桥接服务并常驻运行，直至收到 `close()` 或取消信号。"""
        await self.start()
        try:
            await self._stop_event.wait()
        except asyncio.CancelledError:
            raise

    async def close(self) -> None:
        """幂等释放桥接服务端、WS 连接与发现文件。"""
        if self._closed:
            return
        self._closed = True
        if self._trace_listener_registered and self._turn_trace_recorder is not None:
            self._turn_trace_recorder.remove_summary_listener(self._trace_summary_callback)
            self._trace_listener_registered = False
        self._stop_event.set()
        await self._server.close()

    def _on_turn_trace_summary(self, summary: Mapping[str, Any]) -> None:
        """接收 4 字段白名单摘要回调并推送 `turn_traced` WS 事件（失败静默）。"""
        if self._closed or not self._server.is_running:
            return
        try:
            filtered = {k: summary[k] for k in TURN_TRACE_WS_SUMMARY_KEYS if k in summary}
            if not filtered:
                return
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is not None and (self._loop is None or running_loop is self._loop):
                self._safe_broadcast_event("turn_traced", filtered)
            elif self._loop is not None and not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._safe_broadcast_event, "turn_traced", filtered)
        except Exception as exc:
            logger.debug(
                "桌面 WS 推送 turn_traced 摘要失败（已静默忽略）: %s",
                sanitize_desktop_text(str(exc), max_chars=160),
            )

    # === ChannelAdapter 标准出站接口 ===
    def _safe_broadcast_event(
        self,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
    ) -> int | None:
        try:
            return self._server.broadcast_event(event_type, payload)
        except Exception as exc:
            logger.debug(
                "桌面 WS 广播 %s 失败（已忽略，不影响主链路）: %s",
                event_type,
                sanitize_desktop_text(str(exc), max_chars=160),
            )
            return None

    async def send_text_with_outcome(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> SendOutcome:
        del reply_message_id
        if self._closed or not self._server.is_running:
            return SendOutcome(status=SendStatus.FAILED, reason="desktop_bridge_not_running")

        msg_id = self._next_message_id()
        safe_text = sanitize_desktop_text(str(text or ""), max_chars=DESKTOP_MAX_CHAT_TEXT_CHARS)
        active_capture = _ACTIVE_TURN_CAPTURE.get()
        if (
            active_capture is not None
            and active_capture.adapter_id == id(self)
            and is_private
            and target_id == "owner"
        ):
            active_capture.bubbles.append(safe_text)
            active_capture.message_ids.append(msg_id)
            active_capture.statuses.append(SendStatus.SENT)

        self._safe_broadcast_event(
            "chat_bubble",
            {
                "message_id": msg_id,
                "text": safe_text,
                "is_private": bool(is_private),
                "session_id": (
                    DESKTOP_OWNER_SESSION_ID if is_private else f"desktop:target:{target_id}"
                ),
            },
        )
        return SendOutcome(status=SendStatus.SENT, message_id=msg_id)

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        outcome = await self.send_text_with_outcome(
            target_id=target_id,
            text=text,
            is_private=is_private,
            reply_message_id=reply_message_id,
        )
        return outcome.message_id if outcome.sent else None

    async def send_image_with_outcome(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
    ) -> SendOutcome:
        del at_user_ids
        if self._closed or not self._server.is_running:
            return SendOutcome(status=SendStatus.FAILED, reason="desktop_bridge_not_running")

        msg_id = self._next_message_id()
        # 仅透传表情包名称，严禁透传宿主绝对路径
        sticker_label = sanitize_desktop_text(Path(image_path).stem, max_chars=64) or "sticker"
        active_capture = _ACTIVE_TURN_CAPTURE.get()
        if (
            active_capture is not None
            and active_capture.adapter_id == id(self)
            and is_private
            and target_id == "owner"
        ):
            active_capture.message_ids.append(msg_id)
            active_capture.statuses.append(SendStatus.SENT)
        self._safe_broadcast_event(
            "chat_bubble",
            {
                "message_id": msg_id,
                "text": "",
                "sticker_name": sticker_label,
                "kind": "image",
                "is_private": bool(is_private),
                "session_id": (
                    DESKTOP_OWNER_SESSION_ID if is_private else f"desktop:target:{target_id}"
                ),
            },
        )
        return SendOutcome(status=SendStatus.SENT, message_id=msg_id)

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
    ) -> ExternalMessageId | None:
        outcome = await self.send_image_with_outcome(
            target_id=target_id,
            image_path=image_path,
            is_private=is_private,
            at_user_ids=at_user_ids,
        )
        return outcome.message_id if outcome.sent else None

    # === 内部快照构建与事件推送 ===
    def _build_state_snapshot(self, boot_id: str, event_seq: int) -> DesktopStateSnapshot:
        state_payload = self._host.get_desktop_state_payload()
        dashboard_payload = self._host.get_desktop_dashboard_payload()
        budget_payload = self._host.get_desktop_token_budget_payload()
        provider_payload = self._host.get_desktop_provider_health_payload()
        micro_inputs = self._host.get_desktop_micro_state_inputs()

        affect_raw = state_payload.get("affect")
        affect_view = DesktopAffectView.from_mapping(
            affect_raw if isinstance(affect_raw, Mapping) else None
        )
        levels_raw = state_payload.get("levels")
        levels_map = levels_raw if isinstance(levels_raw, Mapping) else {}
        wake_raw = state_payload.get("wake_state")
        wake_map = wake_raw if isinstance(wake_raw, Mapping) else {}

        raw_mode = _pick_first_not_none(
            micro_inputs.get("activity_mode"),
            state_payload.get("activity_mode"),
            default="活跃",
        )
        activity_mode = str(raw_mode) if str(raw_mode).strip() else "活跃"
        energy = float(
            _pick_first_not_none(
                micro_inputs.get("energy"),
                levels_map.get("energy"),
                default=80.0,
            )
        )
        satiety = float(
            _pick_first_not_none(
                micro_inputs.get("satiety"),
                levels_map.get("satiety"),
                default=70.0,
            )
        )
        pending_count = int(
            _pick_first_not_none(
                micro_inputs.get("pending_approval_count"),
                state_payload.get("pending_approval_count"),
                default=0,
            )
        )
        first_affect = affect_view.active_items[0] if affect_view.active_items else None
        affect_flavor_id = str(
            micro_inputs.get("affect_flavor_id")
            or (first_affect.flavor_id if first_affect is not None else "")
        )
        affect_stage = str(
            micro_inputs.get("affect_stage")
            or (first_affect.stage if first_affect is not None else "")
        )
        bg_activity = (
            self._background_activity
            if self._background_activity != "none"
            else str(micro_inputs.get("background_activity", "none") or "none")
        )
        is_awake_recently = bool(
            _pick_first_not_none(
                micro_inputs.get("is_awake_recently"),
                wake_map.get("is_awake_recently"),
                default=False,
            )
        )
        micro_state = derive_desktop_micro_state(
            activity_mode=activity_mode,
            energy=energy,
            satiety=satiety,
            affect_flavor_id=affect_flavor_id or None,
            affect_stage=affect_stage or None,
            is_awake_recently=is_awake_recently,
            pending_approval_count=pending_count,
            background_activity=bg_activity,
            expression_avatar_motion=str(micro_inputs.get("expression_avatar_motion", "") or ""),
        )
        updated_at = int(
            _pick_first_not_none(state_payload.get("updated_at"), default=int(time.time()))
        )
        return DesktopStateSnapshot(
            boot_id=boot_id,
            event_seq=event_seq,
            activity_mode=activity_mode,
            levels=levels_map,
            affect=affect_view,
            wake_state=wake_map,
            dashboard=dashboard_payload,
            token_budget=budget_payload,
            provider_health=provider_payload,
            pending_approval_count=pending_count,
            micro_state=micro_state,
            background_glint=micro_state.background_glint,
            updated_at=updated_at,
        )

    @staticmethod
    def _affect_signature(affect: DesktopAffectView) -> tuple[tuple[str, str, str], ...]:
        return tuple(
            (item.flavor_id, item.stage, item.target_scope) for item in affect.active_items
        )

    def _broadcast_state_and_affect_diff(self, *, force_state: bool = True) -> DesktopStateSnapshot:
        snapshot = self._build_state_snapshot(self._server.boot_id, self._server.event_seq)
        sig = self._affect_signature(snapshot.affect)
        if self._last_affect_signature is not None and sig != self._last_affect_signature:
            self._safe_broadcast_event("affect_changed", snapshot.affect.to_dict())
        elif self._last_affect_signature is None and sig:
            self._safe_broadcast_event("affect_changed", snapshot.affect.to_dict())
        self._last_affect_signature = sig

        snapshot = self._build_state_snapshot(self._server.boot_id, self._server.event_seq)
        try:
            pushed_seq = self._server.broadcast_state_updated(snapshot.to_dict(), force=force_state)
            if pushed_seq is not None and pushed_seq != snapshot.event_seq:
                snapshot = self._build_state_snapshot(self._server.boot_id, pushed_seq)
        except Exception as exc:
            logger.debug(
                "桌面 WS 广播 state_updated 失败（已忽略，不影响主链路）: %s",
                sanitize_desktop_text(str(exc), max_chars=160),
            )
        return snapshot

    # === 桥接业务处理器（由 DesktopBridgeServer 鉴权后调用） ===
    async def _handle_chat_send(self, text: str) -> Mapping[str, Any]:
        async with self._chat_lock:
            capture = _ChatTurnCapture(adapter_id=id(self))
            capture_token = _ACTIVE_TURN_CAPTURE.set(capture)
            self._background_activity = "thinking"
            self._safe_broadcast_event("background_activity", {"activity": "thinking"})
            try:
                inbound_msg_id = self._next_message_id()
                msg = IncomingMessage(
                    platform=DESKTOP_PLATFORM,
                    session_id=DESKTOP_OWNER_SESSION_ID,
                    target_id="owner",
                    user_id=DESKTOP_OWNER_USER_ID,
                    self_id=DESKTOP_SELF_USER_ID,
                    message_id=inbound_msg_id,
                    nickname=self._owner_nickname,
                    text=text,
                    display_content=text,
                    is_private=True,
                    is_at_bot=True,
                )
                await self._host.handle_incoming(msg, self)
            finally:
                _ACTIVE_TURN_CAPTURE.reset(capture_token)
                self._background_activity = "none"
                self._safe_broadcast_event("background_activity", {"activity": "none"})

            if any(st is SendStatus.SENT for st in capture.statuses):
                send_status = SendStatus.SENT.value
            elif any(st is SendStatus.UNCONFIRMED for st in capture.statuses):
                send_status = SendStatus.UNCONFIRMED.value
            elif any(st is SendStatus.FAILED for st in capture.statuses):
                send_status = SendStatus.FAILED.value
            else:
                send_status = "skipped"

            reply_text = "\n".join(b for b in capture.bubbles if b)
            reply_payload = {
                "ok": send_status == SendStatus.SENT.value,
                "send_status": send_status,
                "reply_text": reply_text,
                "bubbles": list(capture.bubbles),
                "message_ids": list(capture.message_ids),
                "session_id": DESKTOP_OWNER_SESSION_ID,
            }
            self._safe_broadcast_event("chat_reply", reply_payload)
            self._broadcast_state_and_affect_diff(force_state=True)
            return reply_payload

    async def _handle_feed(self, food_name: str | None) -> DesktopFeedResult:
        raw = self._host.feed_pet(food_name, feeder_user_id=DESKTOP_OWNER_USER_ID)
        result = DesktopFeedResult.from_mapping(raw)
        self._broadcast_state_and_affect_diff(force_state=True)
        return result

    async def _handle_touch(self, event: DesktopTouchEvent) -> Mapping[str, Any]:
        # 始终使用服务端当前时间戳执行冷却校验，防止客户端伪造 client_ts 绕过冷却门禁
        raw = self._host.record_desktop_touch(
            zone=event.zone,
            gesture=event.gesture,
            now_ts=None,
        )
        cleaned = sanitize_desktop_payload(raw)
        if isinstance(cleaned, Mapping) and cleaned.get("accepted"):
            self._broadcast_state_and_affect_diff(force_state=True)
        return cleaned if isinstance(cleaned, Mapping) else {"accepted": False}

    async def _handle_list_pending_memories(
        self, limit: int
    ) -> Sequence[DesktopMemoryCandidateView]:
        raw_items = self._host.list_pending_memory_candidates(limit=limit)
        views: list[DesktopMemoryCandidateView] = []
        for item in raw_items:
            if isinstance(item, Mapping):
                try:
                    views.append(DesktopMemoryCandidateView.from_mapping(item))
                except ValueError:
                    continue
        return views

    async def _handle_approve_memory(self, candidate_id: int) -> Mapping[str, Any]:
        raw = self._host.approve_memory_candidate(
            candidate_id,
            operator_user_id=DESKTOP_OWNER_USER_ID,
        )
        cleaned = sanitize_desktop_payload(raw)
        result_map = dict(cleaned) if isinstance(cleaned, Mapping) else {"ok": False}
        snapshot = self._build_state_snapshot(self._server.boot_id, self._server.event_seq)
        self._safe_broadcast_event(
            "pending_memory_changed",
            {
                "action": "approve",
                "candidate_id": candidate_id,
                "result": str(result_map.get("result", "")),
                "ok": bool(result_map.get("ok", False)),
                "pending_approval_count": snapshot.pending_approval_count,
            },
        )
        self._broadcast_state_and_affect_diff(force_state=True)
        return result_map

    async def _handle_reject_memory(self, candidate_id: int) -> Mapping[str, Any]:
        raw = self._host.reject_memory_candidate(
            candidate_id,
            operator_user_id=DESKTOP_OWNER_USER_ID,
        )
        cleaned = sanitize_desktop_payload(raw)
        result_map = dict(cleaned) if isinstance(cleaned, Mapping) else {"ok": False}
        snapshot = self._build_state_snapshot(self._server.boot_id, self._server.event_seq)
        self._safe_broadcast_event(
            "pending_memory_changed",
            {
                "action": "reject",
                "candidate_id": candidate_id,
                "result": str(result_map.get("result", "")),
                "ok": bool(result_map.get("ok", False)),
                "pending_approval_count": snapshot.pending_approval_count,
            },
        )
        self._broadcast_state_and_affect_diff(force_state=True)
        return result_map

    async def _handle_doctor_summary(self) -> DesktopDoctorSummary:
        now_mono = time.monotonic()
        if (
            self._doctor_cache is not None
            and self._doctor_cache_ttl_seconds > 0.0
            and (now_mono - self._doctor_cache_mono) < self._doctor_cache_ttl_seconds
        ):
            return self._doctor_cache
        raw = self._host.get_desktop_doctor_summary()
        summary = DesktopDoctorSummary.from_mapping(raw, checked_at=int(time.time()))
        self._doctor_cache = summary
        self._doctor_cache_mono = now_mono
        return summary

    async def _handle_get_turn_traces(self, limit: int) -> Mapping[str, Any]:
        recorder = self._turn_trace_recorder
        if recorder is not None:
            if not recorder.enabled:
                return {"enabled": False, "items": []}
            items = list(self._host.get_desktop_turn_traces(limit=limit))
            return {"enabled": True, "items": items}
        items = list(self._host.get_desktop_turn_traces(limit=limit))
        enabled = bool(getattr(self._host, "turn_trace_enabled", bool(items)))
        if not enabled:
            return {"enabled": False, "items": []}
        return {"enabled": True, "items": items}
