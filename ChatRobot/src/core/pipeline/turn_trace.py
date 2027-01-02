"""单轮决策追踪（Turn Trace）：只读、默认关闭、零内容、纯内存环形缓冲。

职责与边界：
- 严格遵守白名单字段与零内容契约：只记录枚举、计数、数值、整数主键与加盐哈希，
  绝不记录消息正文、回复正文、Prompt、记忆正文、设定、搜索结果、原始 ID、凭证或绝对路径；
- 零副作用：不调用 LLM、不访问 SQLite、不写盘（使用进程内内存随机盐复用
  `TelemetryWriter.compute_scope_hash`）、不触碰 `fixed_system_prefix`；
- 关闭时返回单例 `NULL_TURN_TRACE_BUILDER`（零堆分配、零开销）；
- 全路径失败静默：构建或记录异常仅打 debug 日志并丢弃本条追踪，绝不影响主流程；
- 只写不读隔离：`get_recent_traces()` 仅允许 `core/desktop_service.py` 调用（由 AST 守卫锁死）。
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from typing import Any

from core.config_values import (
    TURN_TRACE_MAX_ITEMS_DEFAULT,
    TURN_TRACE_MAX_ITEMS_MAX,
    TURN_TRACE_MAX_ITEMS_MIN,
)
from core.persona.affect_flavors import FLAVOR_LABELS_ZH
from core.telemetry import TelemetryWriter

logger = logging.getLogger("jiqimao.brain")

TURN_TRACE_SOURCE_NAMES: tuple[str, ...] = (
    "lore",
    "memes",
    "timeline",
    "changelog",
    "deep_memories",
    "self_knowledge",
    "owner_memory",
    "skill",
    "web_search",
    "stickers",
)
TURN_TRACE_WS_SUMMARY_KEYS: frozenset[str] = frozenset(
    {"trace_id", "session_kind", "send_outcome", "total_ms"}
)

_ALLOWED_SESSION_KINDS = frozenset(
    {"owner_private", "private", "group", "public_feed", "public_thread", "desktop"}
)
_ALLOWED_TRIGGER_KINDS = frozenset(
    {
        "owner_dm",
        "private_dm",
        "desktop_dm",
        "direct",
        "followup",
        "ambient",
        "public_mention",
        "public_comment",
        "unknown",
    }
)
_ALLOWED_ACTIVITY_MODES = frozenset({"活跃", "摸鱼", "犯困", "休眠", "unknown"})
_ALLOWED_THINKING_LEVELS = frozenset({"", "minimal", "low", "medium", "high", "xhigh"})
_ALLOWED_LENGTH_BUDGETS = frozenset(
    {
        "short",
        "medium",
        "long",
        "public_short",
        "question_focused",
        "private_natural",
        "group_concise",
        "adaptive_compact",
        "adaptive_extended",
        "default",
    }
)
_ALLOWED_PROVIDER_SLOTS = frozenset({"", "primary", "fallback", "chat"})
_ALLOWED_SEND_OUTCOMES = frozenset({"SENT", "FAILED", "UNCONFIRMED", "PASS", "SKIPPED"})
_ALLOWED_TOOL_DECISIONS = frozenset({"allowed", "denied", "timeout", "deferred", "error"})
_ALLOWED_WEB_SEARCH_REASONS = frozenset(
    {
        "",
        "triggered",
        "disabled",
        "public_disabled",
        "not_direct",
        "skill_mode_active",
        "self_or_changelog_query",
        "empty_or_command",
        "no_search_intent",
        "unsupported_capability",
        "cooldown",
        "daily_limit",
        "timeout",
        "error",
        "empty_result",
        "unknown",
    }
)
_ALLOWED_STRUCTURED_FAILURES = frozenset(
    {
        "",
        "budget_blocked",
        "llm_error",
        "timeout",
        "rate_limit",
        "auth_error",
        "network_error",
        "provider_error",
        "empty_reply",
        "stale_wake_generation",
        "cancelled",
        "unknown_error",
    }
)
_FAILURE_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("timeout", "timeout"),
    ("rate", "rate_limit"),
    ("429", "rate_limit"),
    ("quota", "rate_limit"),
    ("auth", "auth_error"),
    ("401", "auth_error"),
    ("403", "auth_error"),
    ("network", "network_error"),
    ("connect", "network_error"),
    ("dns", "network_error"),
    ("budget", "budget_blocked"),
    ("provider", "provider_error"),
)
_PRIVATE_ONLY_SOURCES = frozenset(
    {"deep_memories", "owner_memory", "self_knowledge", "lore", "web_search", "stickers"}
)
_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")
_ROUTE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_CUE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{0,48}$")
_SHA12_RE = re.compile(r"^[0-9a-f]{12}$")


def clamp_turn_trace_max_items(value: int) -> int:
    if isinstance(value, bool):
        return TURN_TRACE_MAX_ITEMS_DEFAULT
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return TURN_TRACE_MAX_ITEMS_DEFAULT
    return max(TURN_TRACE_MAX_ITEMS_MIN, min(TURN_TRACE_MAX_ITEMS_MAX, parsed))


def _nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _finite_float(value: Any, default: float = 0.0, digits: int = 2) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return round(num, digits) if math.isfinite(num) else default


def _slug(raw: Any, pattern: re.Pattern[str], fallback: str = "") -> str:
    cleaned = str(raw or "").strip().lower()
    return cleaned if pattern.fullmatch(cleaned) else fallback


def _enum(raw: Any, allowed: frozenset[str], fallback: str, *, lower: bool = False) -> str:
    cleaned = str(raw or "").strip()
    if lower:
        cleaned = cleaned.lower()
    return cleaned if cleaned in allowed else fallback


def compute_fixed_prefix_sha12(fixed_system_prefix: str) -> str:
    if not fixed_system_prefix:
        return ""
    return hashlib.sha256(fixed_system_prefix.encode("utf-8")).hexdigest()[:12]


def normalize_structured_failure(raw: Any) -> str:
    cleaned = str(raw or "").strip().lower()
    if not cleaned or cleaned in _ALLOWED_STRUCTURED_FAILURES:
        return cleaned
    for needle, code in _FAILURE_KEYWORDS:
        if needle in cleaned:
            return code
    return "llm_error"


@dataclass(frozen=True)
class SourceTraceEntry:
    """单个认知来源的零内容统计摘要。"""

    injected: bool = False
    count: int = 0
    chars: int = 0
    ids: tuple[int, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "injected": bool(self.injected),
            "count": _nonneg_int(self.count),
            "chars": _nonneg_int(self.chars),
        }
        if self.ids is not None:
            out["ids"] = [_nonneg_int(i) for i in self.ids if not isinstance(i, bool)]
        return out


@dataclass(frozen=True)
class AffectTraceEntry:
    """Top-2 情绪味道脱敏条目（仅允许静态白名单标签与 [0, 1] 强度）。"""

    label: str
    intensity: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "intensity": max(0.0, min(1.0, _finite_float(self.intensity, digits=3))),
        }


@dataclass(frozen=True)
class ToolCallTraceEntry:
    """单次 AI 工具调用脱敏条目（仅记录工具名与 ExecutionGuard 裁决枚举）。"""

    tool: str
    decision: str

    def to_dict(self) -> dict[str, str]:
        return {"tool": self.tool, "decision": self.decision}


@dataclass(frozen=True)
class TurnTrace:
    """单轮决策追踪不可变白名单 DTO（严格零内容、零原始 ID）。"""

    trace_id: str
    boot_id: str
    seq: int
    started_at: int
    session_kind: str = "group"
    platform: str = "unknown"
    scope_ref: str = ""
    is_direct: bool = False
    is_followup: bool = False
    burst_count: int = 0
    has_images: bool = False
    trigger_kind: str = "unknown"
    perceive_ms: float = 0.0
    cognition_ms: float = 0.0
    plan_ms: float = 0.0
    model_ms: float = 0.0
    delivery_ms: float = 0.0
    total_ms: float = 0.0
    sources: Mapping[str, SourceTraceEntry] = field(default_factory=dict)
    dedup_removed: int = 0
    skill_name: str = ""
    web_search_reason: str = ""
    top_affects: tuple[AffectTraceEntry, ...] = ()
    affect_cue_id: str = ""
    activity_mode: str = "unknown"
    mood_fast: float = 0.0
    mood_slow: float = 60.0
    energy: float = 100.0
    thinking_level: str = ""
    max_bubbles: int = 1
    length_budget: str = "default"
    allow_pass: bool = False
    dynamic_tail_chars: int = 0
    within_cap: bool = True
    fixed_prefix_sha12: str = ""
    provider_slot: str = ""
    route_name: str = ""
    fallback_used: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    tool_calls: tuple[ToolCallTraceEntry, ...] = ()
    structured_failure: str = ""
    send_outcome: str = "SKIPPED"
    bubbles: int = 0
    sticker_sent: bool = False
    is_public_channel: bool = False
    privacy_check_ok: bool = True
    gate2_stripped: int = 0

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for f in fields(self):
            val = getattr(self, f.name)
            if f.name == "sources":
                payload["sources"] = {
                    name: (
                        self.sources.get(name)
                        or SourceTraceEntry(ids=() if name == "deep_memories" else None)
                    ).to_dict()
                    for name in TURN_TRACE_SOURCE_NAMES
                }
            elif f.name == "top_affects":
                payload["top_affects"] = [item.to_dict() for item in self.top_affects[:2]]
            elif f.name == "tool_calls":
                payload["tool_calls"] = [tc.to_dict() for tc in self.tool_calls]
            else:
                payload[f.name] = val
        return payload

    def to_ws_summary(self) -> dict[str, Any]:
        """返回供桌面 WS `turn_traced` 推送的 4 字段白名单摘要。"""
        return {
            "trace_id": self.trace_id,
            "session_kind": self.session_kind,
            "send_outcome": self.send_outcome,
            "total_ms": self.total_ms,
        }


TURN_TRACE_ALLOWED_TOP_KEYS: frozenset[str] = frozenset(f.name for f in fields(TurnTrace))


class NullTurnTraceBuilder:
    """追踪关闭时的零分配空构建器单例。"""

    __slots__ = ()
    is_active: bool = False

    def record_perception(self, **_: Any) -> None:
        return None

    def record_source(self, *_: Any, **__: Any) -> None:
        return None

    def record_cognition(self, **_: Any) -> None:
        return None

    def record_plan(self, **_: Any) -> None:
        return None

    def record_gate2(self, **_: Any) -> None:
        return None

    def record_model(self, **_: Any) -> None:
        return None

    def record_tool_call(self, *_: Any, **__: Any) -> None:
        return None

    def record_delivery(self, **_: Any) -> None:
        return None

    def record_stage_ms(self, *_: Any, **__: Any) -> None:
        return None

    def mark_failure(self, *_: Any, **__: Any) -> None:
        return None

    def finish(self) -> TurnTrace | None:
        return None


NULL_TURN_TRACE_BUILDER = NullTurnTraceBuilder()


_STAGE_TIMING_KEYS = frozenset(
    {"perceive_ms", "cognition_ms", "plan_ms", "model_ms", "delivery_ms"}
)


class TurnTraceBuilder:
    """单轮决策追踪增量构建器（全程失败静默，每个轮次至多提交一次）。"""

    is_active: bool = True

    def __init__(
        self,
        recorder: TurnTraceRecorder,
        *,
        started_at: int | None = None,
        started_mono: float | None = None,
    ) -> None:
        self._recorder = recorder
        self._started_mono = time.monotonic() if started_mono is None else float(started_mono)
        self._finished = False
        self._gate2_violated = False
        self._sources: dict[str, SourceTraceEntry] = {
            name: SourceTraceEntry(ids=() if name == "deep_memories" else None)
            for name in TURN_TRACE_SOURCE_NAMES
        }
        self._tool_calls: list[ToolCallTraceEntry] = []
        self._data: dict[str, Any] = {
            "trace_id": secrets.token_hex(6),
            "started_at": _nonneg_int(int(time.time()) if started_at is None else started_at),
        }

    def record_perception(
        self,
        *,
        session_id: str,
        session_kind: str,
        platform: str,
        is_direct: bool,
        is_followup: bool,
        burst_count: int,
        has_images: bool,
        trigger_kind: str,
        is_public_channel: bool,
    ) -> None:
        try:
            self._data.update(
                scope_ref=self._recorder.compute_scope_ref(session_id),
                session_kind=_enum(session_kind, _ALLOWED_SESSION_KINDS, "group", lower=True),
                platform=_slug(platform, _ROUTE_RE, "unknown"),
                is_direct=bool(is_direct),
                is_followup=bool(is_followup),
                burst_count=_nonneg_int(burst_count),
                has_images=bool(has_images),
                trigger_kind=_enum(trigger_kind, _ALLOWED_TRIGGER_KINDS, "unknown", lower=True),
                is_public_channel=bool(is_public_channel),
            )
        except Exception as exc:
            logger.debug("TurnTraceBuilder.record_perception 忽略异常: %s", type(exc).__name__)

    def record_source(
        self,
        name: str,
        *,
        injected: bool,
        count: int,
        chars: int,
        ids: Sequence[int] | None = None,
    ) -> None:
        try:
            if name not in self._sources:
                return
            safe_ids = (
                tuple(_nonneg_int(i) for i in (ids or ()) if not isinstance(i, bool))
                if name == "deep_memories"
                else None
            )
            self._sources[name] = SourceTraceEntry(
                injected=bool(injected),
                count=_nonneg_int(count),
                chars=_nonneg_int(chars),
                ids=safe_ids,
            )
        except Exception as exc:
            logger.debug("TurnTraceBuilder.record_source 忽略异常: %s", type(exc).__name__)

    def record_cognition(
        self,
        *,
        dedup_removed: int = 0,
        skill_name: str = "",
        web_search_reason: str = "",
        active_affects: Sequence[tuple[str, float]] = (),
        activity_mode: str = "unknown",
        mood_fast: float = 0.0,
        mood_slow: float = 60.0,
        energy: float = 100.0,
    ) -> None:
        try:
            ranked: list[tuple[float, AffectTraceEntry]] = []
            for flavor_id, raw_intensity in active_affects:
                fid = str(flavor_id or "").strip()
                if fid in FLAVOR_LABELS_ZH:
                    val = max(0.0, min(1.0, _finite_float(raw_intensity, digits=3)))
                    ranked.append((val, AffectTraceEntry(FLAVOR_LABELS_ZH[fid], val)))
            ranked.sort(key=lambda pair: pair[0], reverse=True)
            self._data.update(
                dedup_removed=_nonneg_int(dedup_removed),
                skill_name=_slug(skill_name, _SLUG_RE, ""),
                web_search_reason=_enum(
                    web_search_reason, _ALLOWED_WEB_SEARCH_REASONS, "unknown", lower=True
                ),
                top_affects=tuple(entry for _, entry in ranked[:2]),
                activity_mode=_enum(activity_mode, _ALLOWED_ACTIVITY_MODES, "unknown"),
                mood_fast=_finite_float(mood_fast, default=0.0, digits=2),
                mood_slow=_finite_float(mood_slow, default=60.0, digits=2),
                energy=_finite_float(energy, default=100.0, digits=2),
            )
        except Exception as exc:
            logger.debug("TurnTraceBuilder.record_cognition 忽略异常: %s", type(exc).__name__)

    def record_plan(
        self,
        *,
        thinking_level: str,
        max_bubbles: int,
        length_budget: str,
        allow_pass: bool,
        dynamic_tail_chars: int,
        within_cap: bool,
        fixed_prefix_sha12: str,
        affect_cue_id: str = "",
    ) -> None:
        try:
            sha = str(fixed_prefix_sha12 or "").strip().lower()
            cue = str(affect_cue_id or "").strip()
            self._data.update(
                thinking_level=_enum(thinking_level, _ALLOWED_THINKING_LEVELS, "", lower=True),
                max_bubbles=max(1, _nonneg_int(max_bubbles, default=1)),
                length_budget=_enum(length_budget, _ALLOWED_LENGTH_BUDGETS, "default", lower=True),
                allow_pass=bool(allow_pass),
                dynamic_tail_chars=_nonneg_int(dynamic_tail_chars),
                within_cap=bool(within_cap),
                fixed_prefix_sha12=sha if _SHA12_RE.fullmatch(sha) else "",
                affect_cue_id=cue if _CUE_ID_RE.fullmatch(cue) else "",
            )
        except Exception as exc:
            logger.debug("TurnTraceBuilder.record_plan 忽略异常: %s", type(exc).__name__)

    def record_gate2(self, *, stripped_count: int, violated: bool) -> None:
        try:
            self._data["gate2_stripped"] = _nonneg_int(stripped_count)
            self._gate2_violated = bool(violated)
            if self._data.get("is_public_channel") and self._gate2_violated:
                self._data["top_affects"] = ()
                self._data["affect_cue_id"] = ""
        except Exception as exc:
            logger.debug("TurnTraceBuilder.record_gate2 忽略异常: %s", type(exc).__name__)

    def record_model(
        self,
        *,
        provider_slot: str = "",
        route_name: str = "",
        fallback_used: bool = False,
        tokens_in: int = 0,
        tokens_out: int = 0,
        structured_failure: str = "",
        model_ms: float | None = None,
    ) -> None:
        try:
            self._data.update(
                provider_slot=_enum(provider_slot, _ALLOWED_PROVIDER_SLOTS, "", lower=True),
                route_name=_slug(route_name, _ROUTE_RE, ""),
                fallback_used=bool(fallback_used),
                tokens_in=_nonneg_int(tokens_in),
                tokens_out=_nonneg_int(tokens_out),
            )
            if structured_failure:
                self._data["structured_failure"] = normalize_structured_failure(structured_failure)
            if model_ms is not None:
                self._data["model_ms"] = max(0.0, _finite_float(model_ms, digits=2))
        except Exception as exc:
            logger.debug("TurnTraceBuilder.record_model 忽略异常: %s", type(exc).__name__)

    def record_tool_call(self, tool_name: str, decision: str) -> None:
        try:
            self._tool_calls.append(
                ToolCallTraceEntry(
                    tool=_slug(tool_name, _TOOL_NAME_RE, "unknown_tool"),
                    decision=_enum(decision, _ALLOWED_TOOL_DECISIONS, "denied", lower=True),
                )
            )
        except Exception as exc:
            logger.debug("TurnTraceBuilder.record_tool_call 忽略异常: %s", type(exc).__name__)

    def record_delivery(
        self,
        *,
        send_outcome: str,
        bubbles: int = 0,
        sticker_sent: bool = False,
        delivery_ms: float | None = None,
    ) -> None:
        try:
            self._data.update(
                send_outcome=_enum(
                    str(send_outcome or "").strip().upper(), _ALLOWED_SEND_OUTCOMES, "SKIPPED"
                ),
                bubbles=_nonneg_int(bubbles),
                sticker_sent=bool(sticker_sent),
            )
            if delivery_ms is not None:
                self._data["delivery_ms"] = max(0.0, _finite_float(delivery_ms, digits=2))
        except Exception as exc:
            logger.debug("TurnTraceBuilder.record_delivery 忽略异常: %s", type(exc).__name__)

    def record_stage_ms(self, stage: str, elapsed_ms: float) -> None:
        try:
            key = f"{stage}_ms"
            if key in _STAGE_TIMING_KEYS:
                self._data[key] = max(0.0, _finite_float(elapsed_ms, digits=2))
        except Exception as exc:
            logger.debug("TurnTraceBuilder.record_stage_ms 忽略异常: %s", type(exc).__name__)

    def mark_failure(self, failure_code: str, *, send_outcome: str = "FAILED") -> None:
        try:
            self._data["structured_failure"] = normalize_structured_failure(failure_code)
            self._data["send_outcome"] = _enum(
                str(send_outcome or "").strip().upper(), _ALLOWED_SEND_OUTCOMES, "FAILED"
            )
        except Exception as exc:
            logger.debug("TurnTraceBuilder.mark_failure 忽略异常: %s", type(exc).__name__)

    def _compute_privacy_check_ok(self) -> bool:
        if self._gate2_violated:
            return False
        if self._data.get("is_public_channel"):
            if self._data.get("top_affects") or self._data.get("affect_cue_id"):
                return False
            if any(
                self._sources[name].injected
                for name in _PRIVATE_ONLY_SOURCES
                if name in self._sources
            ):
                return False
        return True

    def finish(self) -> TurnTrace | None:
        if self._finished:
            return None
        self._finished = True
        try:
            total_ms = max(0.0, _finite_float((time.monotonic() - self._started_mono) * 1000.0))
            trace = TurnTrace(
                boot_id=self._recorder.boot_id,
                seq=self._recorder.next_seq(),
                total_ms=total_ms,
                sources=dict(self._sources),
                tool_calls=tuple(self._tool_calls),
                privacy_check_ok=self._compute_privacy_check_ok(),
                **self._data,
            )
            self._recorder.record(trace)
            return trace
        except Exception as exc:
            logger.debug("TurnTraceBuilder.finish 忽略异常: %s", type(exc).__name__)
            return None


class TurnTraceRecorder:
    """进程内纯内存环形追踪记录器（默认关闭、线程安全、热重载截断、零落盘）。"""

    def __init__(
        self,
        *,
        enabled: bool = False,
        max_items: int = TURN_TRACE_MAX_ITEMS_DEFAULT,
        boot_id: str | None = None,
        salt: str | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._enabled: bool = bool(enabled)
        self._max_items: int = clamp_turn_trace_max_items(max_items)
        self._boot_id: str = (
            str(boot_id).strip()[:16]
            if (boot_id and str(boot_id).strip())
            else secrets.token_hex(4)
        )
        self._scope_salt: str = (
            str(salt).strip() if (isinstance(salt, str) and salt.strip()) else secrets.token_hex(32)
        )
        self._seq: int = 0
        self._ring: deque[TurnTrace] = deque(maxlen=self._max_items)
        self._listeners: list[Callable[[Mapping[str, Any]], None]] = []

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def max_items(self) -> int:
        return self._max_items

    @property
    def boot_id(self) -> str:
        return self._boot_id

    def update_config(
        self,
        *,
        enabled: bool | None = None,
        max_items: int | None = None,
    ) -> None:
        """热重载开关与环形缓冲容量；容量缩小时保留最新条数截断。"""
        with self._lock:
            if enabled is not None:
                self._enabled = bool(enabled)
            if max_items is not None:
                new_max = clamp_turn_trace_max_items(max_items)
                if new_max != self._max_items:
                    kept = list(self._ring)[-new_max:]
                    self._max_items = new_max
                    self._ring = deque(kept, maxlen=new_max)

    def add_summary_listener(self, listener: Callable[[Mapping[str, Any]], None]) -> None:
        """注册只接收 4 字段 WS 摘要的新增通知回调（不暴露读取接口）。"""
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_summary_listener(self, listener: Callable[[Mapping[str, Any]], None]) -> None:
        with self._lock:
            self._listeners = [cb for cb in self._listeners if cb is not listener]

    def compute_scope_ref(self, session_id: str) -> str:
        return TelemetryWriter.compute_scope_hash(session_id, salt=self._scope_salt)

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def begin_turn(self) -> TurnTraceBuilder | NullTurnTraceBuilder:
        """开启单轮追踪构建器；关闭时返回单例空实现（零分配）。"""
        if not self._enabled:
            return NULL_TURN_TRACE_BUILDER
        return TurnTraceBuilder(self)

    def record(self, trace: TurnTrace) -> None:
        if not self._enabled:
            return
        listeners: list[Callable[[Mapping[str, Any]], None]] = []
        try:
            with self._lock:
                if not self._enabled:
                    return
                self._ring.append(trace)
                if self._listeners:
                    listeners = list(self._listeners)
            if listeners:
                summary = trace.to_ws_summary()
                for cb in listeners:
                    try:
                        cb(summary)
                    except Exception as exc:
                        logger.debug("TurnTrace 摘要监听器异常已静默忽略: %s", type(exc).__name__)
        except Exception as exc:
            logger.debug("TurnTraceRecorder.record 忽略异常: %s", type(exc).__name__)

    def get_recent_traces(
        self, limit: int = TURN_TRACE_MAX_ITEMS_DEFAULT
    ) -> tuple[dict[str, Any], ...]:
        """仅限 `core/desktop_service.py` 调用的只读接口：按时间倒序返回脱敏追踪列表。"""
        with self._lock:
            if not self._enabled:
                return ()
            eff_limit = max(1, min(self._max_items, _nonneg_int(limit, default=self._max_items)))
            items = list(self._ring)
        return tuple(trace.to_dict() for trace in reversed(items[-eff_limit:]))


__all__ = [
    "NULL_TURN_TRACE_BUILDER",
    "TURN_TRACE_ALLOWED_TOP_KEYS",
    "TURN_TRACE_SOURCE_NAMES",
    "TURN_TRACE_WS_SUMMARY_KEYS",
    "AffectTraceEntry",
    "NullTurnTraceBuilder",
    "SourceTraceEntry",
    "ToolCallTraceEntry",
    "TurnTrace",
    "TurnTraceBuilder",
    "TurnTraceRecorder",
    "clamp_turn_trace_max_items",
    "compute_fixed_prefix_sha12",
    "normalize_structured_failure",
]
