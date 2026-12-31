"""Layer 2：B 站评论区双向外设适配器（极薄胶水层，组合 Layer 0 adapters/common + Layer 1 integrations/bilibili）。

职责与边界：
- 负责公开通知轮询、入站/出站确定性 `provocation` 引战下限拦截（严格 fail-closed）、
  `bilibili:thread:{public_token}` 会话键贯通、人工审批队列编排与实弹出站 `outbound_intents` 幂等保护；
- 以核心 `reduce_risk_state` 与 `RuntimeStateRepository` 作为唯一风控决策源，
  镜像同步内存 `CircuitBreaker` 并保留 `SlidingWindowRateLimiter` 进程内细粒度护栏；
- 不负责对话认知与人格决策（统一委托 `BotBrain`），核心 SQLite 中绝不写入 B 站原生线程字段；
- 对外入口：`DryRunCommentRecord`、`BiliSendResult`、`BiliApprovalActionResult`、
  `BiliRiskStatusSnapshot`、`BilibiliAdapter`。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import random
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import httpx

from adapters.bilibili.approval_store import (
    DEFAULT_APPROVAL_TTL_SECONDS,
    BiliApprovalItem,
    BiliApprovalStore,
)
from adapters.bilibili.thread_store import BiliThreadRef, BiliThreadStore
from adapters.common import (
    CircuitBreaker,
    PollingRunner,
    ProcessedEventStore,
    RateLimitConfig,
    RateLimitDecision,
    SlidingWindowRateLimiter,
    sanitize_reply_text,
)
from core.config import Settings
from core.identifiers import (
    ExternalMessageId,
    ExternalMessageIdInput,
    SessionId,
    UserId,
    extract_raw_id,
    make_thread_session_id,
    normalize_external_message_id,
)
from core.memory.runtime_state_store import (
    RuntimeStateRepository,
    ScopeRuntimeState,
    make_risk_global_session_id,
)
from core.protocol import (
    AdapterCapabilities,
    AdapterHostPort,
    ChannelProfile,
    IncomingMessage,
    PlatformAdapter,
    RuntimeEvent,
    RuntimeEventKind,
    SessionScope,
    derive_channel_profile,
)
from core.simulation import (
    DEFAULT_PROVOCATION_THRESHOLD,
    ProvocationFilter,
    ProvocationResult,
    RiskConfig,
    RiskDecision,
    reduce_risk_state,
)
from integrations.bilibili import (
    BILI_RISK_ERROR_CODES,
    BiliAtNotification,
    BiliAuthManager,
    BilibiliClient,
    BiliReplyNotification,
    CredentialRefreshResult,
)
from integrations.common import ReadOnlyAccessError
from platform_constants import BILI_PLATFORM_NAME, BILI_SOURCE_PLATFORM
from skills.video_watcher.protocols import SourceVideoRef, VideoReportReader

logger = logging.getLogger("muai.bili.adapter")

_DEFAULT_CIRCUIT_BREAKER_SECONDS: float = 6 * 3600.0
_DEFAULT_MAX_REPLY_CHARS: int = 180
_DEFAULT_SEND_DELAY_RANGE: tuple[float, float] = (5.0, 15.0)
_MAX_PENDING_REPLY_META: int = 500
_MAX_NOTIFICATION_FAILURE_RETRIES: int = 3
_DEFAULT_RATE_LIMIT_ALERT_COOLDOWN_SECONDS: float = 300.0
_DEFAULT_RATE_LIMIT_BACKOFF_SECONDS: int = 60
_ENDPOINT_SANITIZE_RE = re.compile(r"[^a-z0-9_]+")
_RATE_LIMIT_ADVICE_BY_CATEGORY: dict[str, str] = {
    "http_429_rate_limit": "保持现有凭证与风控状态，按退避秒数延后重试",
    "api_429_rate_limit": "保持现有凭证与风控状态，按退避秒数延后重试",
    "credential_rate_limited": "保留当前凭证文件，等待退避结束后再检查续期",
}


@dataclass(frozen=True)
class DryRunCommentRecord:
    """`BILI_DRY_RUN=true` 演练模式下记录的拟发评快照（供日志审查与离线单测验证）。"""

    oid: int
    root: int
    parent: int
    sender_mid: str
    text: str
    created_at: float


@dataclass(frozen=True)
class BiliSendResult:
    """脱敏的 B 站发评结果，供适配器内部调用方区分失败边界。"""

    ok: bool
    status: Literal[
        "dry_run",
        "sent",
        "pending_approval",
        "rate_limited",
        "http_429_rate_limit",
        "api_429_rate_limit",
        "breaker_open",
        "http_412",
        "network_error",
        "rejected",
    ]
    external_id: str | None = None
    error_category: str = ""
    retry_after_seconds: int | None = None

    @property
    def is_rate_limited(self) -> bool:
        return self.status in {
            "rate_limited",
            "http_429_rate_limit",
            "api_429_rate_limit",
        } or self.error_category in {"http_429_rate_limit", "api_429_rate_limit"}

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return self.external_id == other
        if not isinstance(other, BiliSendResult):
            return NotImplemented
        return (
            self.ok == other.ok
            and self.status == other.status
            and self.external_id == other.external_id
            and self.error_category == other.error_category
            and self.retry_after_seconds == other.retry_after_seconds
        )


@dataclass(frozen=True)
class BiliApprovalActionResult:
    """B 站人工审批操作结果快照。"""

    ok: bool
    status: Literal[
        "sent",
        "rejected",
        "not_found",
        "expired",
        "already_processed",
        "breaker_open",
        "rate_limited",
        "http_429_rate_limit",
        "api_429_rate_limit",
        "http_412",
        "network_error",
        "failed",
    ]
    approval_id: str = ""
    item_status: str = ""
    external_id: str | None = None
    error_category: str = ""
    retry_after_seconds: int | None = None

    @property
    def is_rate_limited(self) -> bool:
        return self.status in {
            "rate_limited",
            "http_429_rate_limit",
            "api_429_rate_limit",
        } or self.error_category in {"http_429_rate_limit", "api_429_rate_limit"}


@dataclass(frozen=True)
class BiliRiskStatusSnapshot:
    """B 站核心风控与细粒度配额只读状态快照（供 `/b站` 与诊断读取）。"""

    breaker_open: bool
    breaker_remaining_seconds: int
    daily_quota_used: int
    daily_quota_limit: int
    daily_quota_remaining: int
    local_date: str
    hour_used: int
    hour_limit: int
    hour_remaining: int


class BilibiliAdapter(PlatformAdapter):
    """B 站评论区双向适配器：仅做通知轮询、安全护栏与协议转换，所有认知与人格由 BotBrain 负责。"""

    platform_name = BILI_PLATFORM_NAME
    capabilities = AdapterCapabilities(
        supports_proactive=False,
        proactive_window_hours=None,
        supports_markdown=False,
        is_public_channel=True,
    )

    def __init__(
        self,
        cfg: Settings,
        brain: AdapterHostPort,
        *,
        client: BilibiliClient | None = None,
        auth: BiliAuthManager | None = None,
        video_reader: VideoReportReader | None = None,
        dedup_store: ProcessedEventStore | None = None,
        rate_limiter: SlidingWindowRateLimiter | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        on_risk_alert: Callable[[str], Awaitable[Any] | Any] | None = None,
        poll_interval_range: tuple[float, float] = (60.0, 90.0),
        send_delay_range: tuple[float, float] = _DEFAULT_SEND_DELAY_RANGE,
        max_reply_chars: int = _DEFAULT_MAX_REPLY_CHARS,
        thread_store: BiliThreadStore | None = None,
        approval_store: BiliApprovalStore | None = None,
        http_client: httpx.AsyncClient | None = None,
        runtime_state_repo: RuntimeStateRepository | None = None,
        sleep_hours: tuple[int, int] | Callable[[], tuple[int, int]] | None = None,
        provocation_filter: ProvocationFilter | None = None,
        risk_config: RiskConfig | None = None,
        wall_clock: Callable[[], float] | None = None,
        local_date_fn: Callable[[int], str] | None = None,
        rate_limit_alert_cooldown_seconds: float = _DEFAULT_RATE_LIMIT_ALERT_COOLDOWN_SECONDS,
    ) -> None:
        self.cfg = cfg
        self.brain: AdapterHostPort = brain
        self._wall_clock: Callable[[], float] = wall_clock or time.time
        self._local_date_fn: Callable[[int], str] = local_date_fn or (
            lambda ts: time.strftime("%Y-%m-%d", time.localtime(ts))
        )
        self.auth = auth or BiliAuthManager(cfg.bili_credentials_path)
        self.client = client or BilibiliClient(auth=self.auth, http_client=http_client)
        self._video_reader = video_reader
        self.thread_store = thread_store or BiliThreadStore(
            cfg.runtime_dir / "bili_thread_store.json"
        )
        self.approval_store = approval_store or BiliApprovalStore(
            cfg.runtime_dir / "bili_approval_queue.json"
        )
        self.dedup_store = dedup_store or ProcessedEventStore(
            cfg.runtime_dir / "bili_processed_events.json"
        )
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter(
            RateLimitConfig(
                min_global_interval_seconds=45.0,
                max_per_hour=5,
                max_per_day=15,
                per_user_cooldown_seconds=600.0,
                per_user_max_per_day=3,
                per_target_max_per_day=3,
                per_thread_max_total=max(1, int(getattr(cfg, "bili_thread_max_replies", 2) or 2)),
            )
        )
        self.circuit_breaker = circuit_breaker or CircuitBreaker(
            cooldown_seconds=_DEFAULT_CIRCUIT_BREAKER_SECONDS,
            max_consecutive_failures=2,
            trip_error_codes=BILI_RISK_ERROR_CODES,
        )
        resolved_repo = runtime_state_repo
        if resolved_repo is None:
            # 临时过渡兼容路径：仅兼容未显式传入 runtime_state_repo 的既有 BotBrain 调用方；
            # 严禁将 BotBrain 作为适配器类型契约或在此新增新的 brain.* 属性读取。
            brain_memory = getattr(brain, "memory", None)
            candidate_repo = getattr(brain_memory, "runtime_state", None)
            if isinstance(candidate_repo, RuntimeStateRepository):
                resolved_repo = candidate_repo
        self.runtime_state_repo: RuntimeStateRepository | None = resolved_repo
        self._global_risk_session_id: SessionId = make_risk_global_session_id(self.platform_name)
        self._risk_config: RiskConfig = risk_config or RiskConfig(
            cooldown_seconds=45,
            daily_quota_limit=15,
            max_consecutive_failures=2,
            breaker_duration_seconds=int(_DEFAULT_CIRCUIT_BREAKER_SECONDS),
            risk_error_codes=frozenset(str(c) for c in BILI_RISK_ERROR_CODES),
        )
        self._explicit_provocation_filter = provocation_filter is not None
        self._provocation_filter: ProvocationFilter = provocation_filter or ProvocationFilter(
            rules_path=getattr(cfg, "provocation_rules_path", None)
        )
        self._ephemeral_runtime_states: dict[SessionId, ScopeRuntimeState] = {}
        self._dry_run_runtime_states: dict[SessionId, ScopeRuntimeState] = {}
        self._on_risk_alert = on_risk_alert
        self._rate_limit_alert_cooldown_seconds: float = max(
            0.0, float(rate_limit_alert_cooldown_seconds)
        )
        self._rate_limit_alert_last_sent_ts: dict[str, float] = {}
        self._send_delay_range = send_delay_range
        self.max_reply_chars = max(20, int(max_reply_chars))
        self._pending_reply_meta: dict[ExternalMessageId, dict[str, Any]] = {}
        self._pending_public_tokens: dict[ExternalMessageId, dict[str, Any]] = {}
        self._notification_failures: dict[str, int] = {}
        self._notification_skipped: set[str] = set()
        self.dry_run_records: list[DryRunCommentRecord] = []
        self._stop_event = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._closed = False
        self._risk_alert_message: str | None = None
        self._approval_notify_message: str | None = None

        self._recover_persistent_risk_and_intents()

        resolved_sleep_hours: tuple[int, int]
        if sleep_hours is not None:
            raw_sleep_hours = sleep_hours() if callable(sleep_hours) else sleep_hours
            resolved_sleep_hours = (int(raw_sleep_hours[0]), int(raw_sleep_hours[1]))
        else:
            # 临时过渡兼容路径：仅兼容未显式传入 sleep_hours 的既有 BotBrain 调用方；
            # 严禁将 BotBrain 作为适配器类型契约或在此新增新的 brain.* 属性读取。
            fallback_sleep_hours = getattr(
                getattr(getattr(brain, "state_engine", None), "knobs", None),
                "sleep_hours",
                (1, 8),
            )
            resolved_sleep_hours = (int(fallback_sleep_hours[0]), int(fallback_sleep_hours[1]))
        self.polling_runner = PollingRunner(
            poll_fn=self.poll_once,
            min_interval_seconds=poll_interval_range[0],
            max_interval_seconds=poll_interval_range[1],
            sleep_hours=resolved_sleep_hours,
        )
        # 遵守 AGENTS.md 红线 #5：满足 AdapterHostPort 的宿主须在 __init__ 末尾立即注册；
        # 保留 hasattr 守卫以兼容既有风控单测传入占位的非宿主对象（过渡兼容）。
        if hasattr(brain, "register_adapter"):
            brain.register_adapter(self)

    @property
    def dry_run(self) -> bool:
        return bool(getattr(self.cfg, "bili_dry_run", True))

    @property
    def comment_mode(self) -> str:
        return str(getattr(self.cfg, "bili_comment_mode", "at_only") or "at_only").strip().lower()

    def _now_wall_ts(self) -> int:
        return max(0, int(self._wall_clock()))

    def _local_date_for(self, now_wall_ts: int) -> str:
        return self._local_date_fn(now_wall_ts)

    def _derive_thread_profile(self, thread_session_id: SessionId) -> ChannelProfile:
        max_turns = max(1, int(getattr(self.cfg, "bili_thread_max_replies", 2) or 2))
        scope = SessionScope(
            platform=self.platform_name,
            session_id=thread_session_id,
            target_id=extract_raw_id(thread_session_id),
            is_private=False,
            is_public_channel=True,
        )
        return derive_channel_profile(
            self.capabilities,
            scope,
            max_thread_turns=max_turns,
        )

    def _get_provocation_filter(self) -> ProvocationFilter:
        if self._explicit_provocation_filter:
            return self._provocation_filter
        raw_path = getattr(self.cfg, "provocation_rules_path", None)
        resolved = Path(raw_path) if raw_path is not None else None
        if resolved != self._provocation_filter.rules_path:
            self._provocation_filter = ProvocationFilter(rules_path=resolved)
        return self._provocation_filter

    def _evaluate_provocation(
        self,
        texts: str | Sequence[str | None],
        *,
        profile: ChannelProfile,
    ) -> ProvocationResult:
        if hasattr(self.cfg, "bili_provocation_threshold"):
            threshold: Any = self.cfg.bili_provocation_threshold
        else:
            threshold = DEFAULT_PROVOCATION_THRESHOLD
        return self._get_provocation_filter().evaluate(
            texts,
            profile=profile,
            threshold=threshold,
        )

    def _mirror_circuit_breaker_from_state(
        self,
        global_state: ScopeRuntimeState,
        *,
        now_wall_ts: int | None = None,
    ) -> None:
        """将持久化全局熔断运行态镜像同步至内存 `self.circuit_breaker`（含精确剩余冷却秒数）。"""
        ts = int(now_wall_ts if now_wall_ts is not None else self._now_wall_ts())
        if global_state.breaker_open_until_ts > ts:
            self.circuit_breaker._open_until_ts = float(global_state.breaker_open_until_ts)
            self.circuit_breaker._consecutive_failures = int(global_state.consecutive_failures)
            self.circuit_breaker._last_trip_reason = str(
                global_state.last_trip_reason or "persisted_breaker"
            )
        else:
            self.circuit_breaker._open_until_ts = 0.0
            self.circuit_breaker._consecutive_failures = int(global_state.consecutive_failures)
            self.circuit_breaker._last_trip_reason = (
                str(global_state.last_trip_reason) if global_state.consecutive_failures > 0 else ""
            )

    def _recover_persistent_risk_and_intents(self) -> None:
        """启动初始化：镜像同步持久化熔断态，并将遗留 pending 出站意图恢复为 aborted / failed。"""
        if self.runtime_state_repo is None:
            return
        ts = self._now_wall_ts()
        global_state = self.runtime_state_repo.get_or_default(self._global_risk_session_id)
        self._mirror_circuit_breaker_from_state(global_state, now_wall_ts=ts)

        aborted_intents = self.runtime_state_repo.abort_pending_intents(
            platform=self.platform_name,
            error_category="crash_uncertain",
            now_ts=ts,
        )
        for intent in aborted_intents:
            if intent.intent_key.startswith("bili_approval:"):
                aid = intent.intent_key[len("bili_approval:") :].strip()
                if aid:
                    self.approval_store.mark_failed(
                        aid,
                        reason="crash_uncertain",
                        now_ts=ts,
                    )

        for pending_item in self.approval_store.list_pending(now_ts=ts):
            existing = self.runtime_state_repo.get_outbound_intent(
                f"bili_approval:{pending_item.approval_id}"
            )
            if existing is not None:
                self.approval_store.mark_failed(
                    pending_item.approval_id,
                    reason="crash_uncertain",
                    now_ts=ts,
                )

    def _load_global_risk_state(self) -> ScopeRuntimeState:
        if self.runtime_state_repo is not None:
            return self.runtime_state_repo.get_or_default(self._global_risk_session_id)
        return self._ephemeral_runtime_states.get(
            self._global_risk_session_id,
            ScopeRuntimeState(session_id=self._global_risk_session_id),
        )

    def _load_risk_states(
        self,
        thread_session_id: SessionId,
        *,
        use_dry_run_state: bool = False,
    ) -> tuple[ScopeRuntimeState, ScopeRuntimeState]:
        if use_dry_run_state:
            persisted_global = self._load_global_risk_state()
            dry_global = self._dry_run_runtime_states.get(
                self._global_risk_session_id,
                ScopeRuntimeState(session_id=self._global_risk_session_id),
            )
            if persisted_global.breaker_open_until_ts > dry_global.breaker_open_until_ts:
                dry_global = replace(
                    dry_global,
                    breaker_open_until_ts=persisted_global.breaker_open_until_ts,
                    last_trip_reason=(
                        persisted_global.last_trip_reason or dry_global.last_trip_reason
                    ),
                )
            dry_thread = self._dry_run_runtime_states.get(
                thread_session_id,
                ScopeRuntimeState(session_id=thread_session_id),
            )
            return dry_global, dry_thread

        if self.runtime_state_repo is not None:
            global_state, thread_state = self.runtime_state_repo.get_risk_states(
                self._global_risk_session_id,
                thread_session_id,
            )
            assert thread_state is not None
            return global_state, thread_state

        return (
            self._ephemeral_runtime_states.get(
                self._global_risk_session_id,
                ScopeRuntimeState(session_id=self._global_risk_session_id),
            ),
            self._ephemeral_runtime_states.get(
                thread_session_id,
                ScopeRuntimeState(session_id=thread_session_id),
            ),
        )

    def _save_risk_states(
        self,
        global_state: ScopeRuntimeState,
        thread_state: ScopeRuntimeState | None = None,
        *,
        now_ts: int,
    ) -> None:
        if self.runtime_state_repo is not None:
            self.runtime_state_repo.save_risk_states(
                global_state,
                thread_state,
                now_ts=now_ts,
            )
            return
        self._ephemeral_runtime_states[global_state.session_id] = replace(
            global_state, updated_at=now_ts
        )
        if thread_state is not None:
            self._ephemeral_runtime_states[thread_state.session_id] = replace(
                thread_state, updated_at=now_ts
            )

    def _advance_dry_run_publish_succeeded(
        self,
        *,
        thread_session_id: SessionId,
        count_thread_turn: bool,
        now_ts: int,
    ) -> None:
        """演练模式下仅在内存副本推进风控运行态，绝不污染 SQLite 持久化表。"""
        global_state, thread_state = self._load_risk_states(
            thread_session_id,
            use_dry_run_state=True,
        )
        next_global, next_thread, _ = reduce_risk_state(
            global_state,
            thread_state=thread_state,
            profile=self._derive_thread_profile(thread_session_id),
            event=RuntimeEvent(
                kind=RuntimeEventKind.PUBLISH_SUCCEEDED,
                count_thread_turn=count_thread_turn,
            ),
            config=self._risk_config,
            now_wall_ts=now_ts,
            local_date=self._local_date_for(now_ts),
        )
        self._dry_run_runtime_states[next_global.session_id] = next_global
        if next_thread is not None:
            self._dry_run_runtime_states[next_thread.session_id] = next_thread

    def _check_fine_grained_rate_limits(
        self,
        *,
        user_id: str,
        target_id: str,
        now_ts: float,
    ) -> RateLimitDecision:
        """在核心风控判定后保留进程内细粒度附加护栏。"""
        summary = self.rate_limiter.quota_summary(now_ts)
        cfg_rl = self.rate_limiter.config
        if summary["max_hour"] > 0 and summary["used_hour"] >= summary["max_hour"]:
            hour_cutoff = now_ts - 3600.0
            hour_events = [t for t in self.rate_limiter._global_ts if t >= hour_cutoff]
            retry = max(0.0, (hour_events[0] + 3600.0) - now_ts) if hour_events else 0.0
            return RateLimitDecision(
                allowed=False,
                reason="global_hour_cap",
                retry_after_seconds=retry,
            )

        uid = (user_id or "").strip()
        if uid:
            u_bucket = self.rate_limiter._user_ts.get(uid)
            if u_bucket:
                if cfg_rl.per_user_cooldown_seconds > 0:
                    u_elapsed = now_ts - u_bucket[-1]
                    if u_elapsed < cfg_rl.per_user_cooldown_seconds:
                        return RateLimitDecision(
                            allowed=False,
                            reason="per_user_cooldown",
                            retry_after_seconds=cfg_rl.per_user_cooldown_seconds - u_elapsed,
                        )
                if cfg_rl.per_user_max_per_day > 0 and len(u_bucket) >= cfg_rl.per_user_max_per_day:
                    retry = max(0.0, (u_bucket[0] + 86400.0) - now_ts)
                    return RateLimitDecision(
                        allowed=False,
                        reason="per_user_day_cap",
                        retry_after_seconds=retry,
                    )

        tid = (target_id or "").strip()
        if tid and cfg_rl.per_target_max_per_day > 0:
            t_bucket = self.rate_limiter._target_ts.get(tid)
            if t_bucket and len(t_bucket) >= cfg_rl.per_target_max_per_day:
                retry = max(0.0, (t_bucket[0] + 86400.0) - now_ts)
                return RateLimitDecision(
                    allowed=False,
                    reason="per_target_day_cap",
                    retry_after_seconds=retry,
                )

        return RateLimitDecision(allowed=True)

    def _is_breaker_currently_open(self, now_ts: int) -> tuple[bool, float]:
        global_state = self._load_global_risk_state()
        self._mirror_circuit_breaker_from_state(global_state, now_wall_ts=now_ts)
        if global_state.breaker_open_until_ts > now_ts:
            return True, float(global_state.breaker_open_until_ts - now_ts)
        return False, 0.0

    def _is_missing_required_runtime_state(self, *, use_dry_run_state: bool = False) -> bool:
        """非 dry-run 路径缺少持久化 `runtime_state_repo` 时严格 fail-closed。"""
        return bool(not self.dry_run and not use_dry_run_state and self.runtime_state_repo is None)

    def _evaluate_publish_gate(
        self,
        *,
        stage: Literal["reply_precheck", "main_precheck", "approve"],
        thread_session_id: SessionId,
        user_id: str,
        target_id: str,
        legacy_thread_id: str,
        count_thread_turn: bool,
        now_ts: int,
        use_dry_run_state: bool = False,
    ) -> tuple[
        bool,
        Literal["", "breaker_open", "rate_limited", "missing_runtime_state"],
        str,
        RiskDecision,
    ]:
        if self._is_missing_required_runtime_state(use_dry_run_state=use_dry_run_state):
            logger.warning(
                "B 站实弹模式缺少持久化 runtime_state_repo，按 fail-closed 拦截发布门禁 "
                "(stage=%s, session=%s)",
                stage,
                thread_session_id,
            )
            return (
                False,
                "missing_runtime_state",
                "missing_runtime_state_repo",
                RiskDecision(allowed=False, reason="missing_runtime_state_repo"),
            )
        local_date = self._local_date_for(now_ts)
        profile = self._derive_thread_profile(thread_session_id)
        global_state, thread_state = self._load_risk_states(
            thread_session_id,
            use_dry_run_state=use_dry_run_state,
        )
        settled_global, _, core_dec = reduce_risk_state(
            global_state,
            thread_state=thread_state,
            profile=profile,
            event=RuntimeEvent(
                kind=RuntimeEventKind.PUBLISH_CHECK,
                count_thread_turn=count_thread_turn,
            ),
            config=self._risk_config,
            now_wall_ts=now_ts,
            local_date=local_date,
        )

        if not use_dry_run_state:
            self._mirror_circuit_breaker_from_state(settled_global, now_wall_ts=now_ts)
        if not core_dec.allowed:
            active_status: Literal["breaker_open", "rate_limited"] = (
                "breaker_open" if core_dec.reason == "breaker_open" else "rate_limited"
            )
            return False, active_status, core_dec.reason, core_dec

        fg_dec = self._check_fine_grained_rate_limits(
            user_id=user_id,
            target_id=target_id,
            now_ts=float(now_ts),
        )
        if not fg_dec.allowed:
            return False, "rate_limited", fg_dec.reason, core_dec
        return True, "", "", core_dec

    def trip_breaker(
        self,
        reason: str = "admin_manual_readonly",
        *,
        now_ts: int | None = None,
    ) -> RiskDecision:
        """手动熔断 B 站写通道：持久化核心 `scope_runtime_state` 并同步镜像内存 `circuit_breaker`。"""
        ts = int(now_ts if now_ts is not None else self._now_wall_ts())
        global_state = self._load_global_risk_state()
        profile = self._derive_thread_profile(
            make_thread_session_id(self.platform_name, "manual_breaker")
        )
        next_global, _, decision = reduce_risk_state(
            global_state,
            thread_state=None,
            profile=profile,
            event=RuntimeEvent(
                kind=RuntimeEventKind.MANUAL_TRIP,
                reason=reason,
                count_thread_turn=False,
            ),
            config=self._risk_config,
            now_wall_ts=ts,
            local_date=self._local_date_for(ts),
        )
        self._save_risk_states(next_global, None, now_ts=ts)
        if self._global_risk_session_id in self._dry_run_runtime_states:
            self._dry_run_runtime_states[self._global_risk_session_id] = replace(
                self._dry_run_runtime_states[self._global_risk_session_id],
                breaker_open_until_ts=next_global.breaker_open_until_ts,
                last_trip_reason=next_global.last_trip_reason,
                updated_at=ts,
            )
        self._mirror_circuit_breaker_from_state(next_global, now_wall_ts=ts)
        return decision

    def reset_breaker(self, *, now_ts: int | None = None) -> RiskDecision:
        """手动解除 B 站写通道熔断：重置核心 `scope_runtime_state` 熔断态并镜像重置内存 `circuit_breaker`。"""
        ts = int(now_ts if now_ts is not None else self._now_wall_ts())
        global_state = self._load_global_risk_state()
        profile = self._derive_thread_profile(
            make_thread_session_id(self.platform_name, "manual_breaker")
        )
        next_global, _, decision = reduce_risk_state(
            global_state,
            thread_state=None,
            profile=profile,
            event=RuntimeEvent(
                kind=RuntimeEventKind.MANUAL_RESET,
                count_thread_turn=False,
            ),
            config=self._risk_config,
            now_wall_ts=ts,
            local_date=self._local_date_for(ts),
        )
        self._save_risk_states(next_global, None, now_ts=ts)
        if self._global_risk_session_id in self._dry_run_runtime_states:
            self._dry_run_runtime_states[self._global_risk_session_id] = replace(
                self._dry_run_runtime_states[self._global_risk_session_id],
                breaker_open_until_ts=0,
                consecutive_failures=0,
                last_trip_reason="",
                updated_at=ts,
            )
        self.circuit_breaker.reset()
        self._mirror_circuit_breaker_from_state(next_global, now_wall_ts=ts)
        return decision

    def get_risk_status_snapshot(self, *, now_ts: int | None = None) -> BiliRiskStatusSnapshot:
        """获取当前核心持久化配额/熔断与进程内小时余量的只读汇总快照。"""
        ts = int(now_ts if now_ts is not None else self._now_wall_ts())
        local_date = self._local_date_for(ts)
        global_state = self._load_global_risk_state()
        profile = self._derive_thread_profile(
            make_thread_session_id(self.platform_name, "status_probe")
        )
        settled_global, _, core_dec = reduce_risk_state(
            global_state,
            thread_state=None,
            profile=profile,
            event=RuntimeEvent(
                kind=RuntimeEventKind.PUBLISH_CHECK,
                count_thread_turn=False,
            ),
            config=self._risk_config,
            now_wall_ts=ts,
            local_date=local_date,
        )
        self._mirror_circuit_breaker_from_state(settled_global, now_wall_ts=ts)
        breaker_open = core_dec.breaker_open
        breaker_rem = core_dec.breaker_remaining_seconds

        q = self.rate_limiter.quota_summary(float(ts))
        return BiliRiskStatusSnapshot(
            breaker_open=breaker_open,
            breaker_remaining_seconds=breaker_rem,
            daily_quota_used=core_dec.daily_quota_used,
            daily_quota_limit=self._risk_config.daily_quota_limit,
            daily_quota_remaining=core_dec.daily_quota_remaining,
            local_date=local_date,
            hour_used=q["used_hour"],
            hour_limit=q["max_hour"],
            hour_remaining=q["remaining_hour"],
        )

    @property
    def _approval_ttl_seconds(self) -> int:
        raw = getattr(self.cfg, "bili_approval_ttl_seconds", DEFAULT_APPROVAL_TTL_SECONDS)
        try:
            value = int(raw or DEFAULT_APPROVAL_TTL_SECONDS)
        except (TypeError, ValueError):
            value = DEFAULT_APPROVAL_TTL_SECONDS
        return max(600, min(172800, value))

    @staticmethod
    def _build_reply_target_hint(cache_key: str) -> str:
        cleaned = (cache_key or "").strip()
        if cleaned.startswith("video:bili:"):
            bvid = cleaned.split(":", 2)[2].strip()
            if bvid:
                return f"视频 {bvid} 评论区"
        return "B 站视频评论区"

    @staticmethod
    def _format_approval_notification(item: BiliApprovalItem) -> str:
        kind_label = "自主主评论" if item.kind == "main_comment" else "评论回复"
        target_desc = item.target_hint or "B 站视频评论区"
        preview = item.text[:80] + ("…" if len(item.text) > 80 else "")
        return (
            f"【B 站评论待审批】ID: {item.approval_id}\n"
            f"- 类型：{kind_label}\n"
            f"- 目标：{target_desc}\n"
            f"- 内容预览：{preview}\n"
            f"请发送 /b站 通过 {item.approval_id} 或 /b站 拒绝 {item.approval_id}（发 /b站 待审 查看队列）"
        )

    async def refresh_credentials_if_needed(
        self, *, force: bool = False
    ) -> CredentialRefreshResult:
        """续期 B 站凭证并通过注入回调发送脱敏结果。"""

        client_getter = getattr(self.client, "_get_client", None)
        if client_getter is None:
            result = CredentialRefreshResult(False, "client_unavailable")
        else:
            try:
                result = await self.auth.refresh_credentials(client_getter(), force=force)
            except Exception:
                result = CredentialRefreshResult(False, "network_error")
        if result.reason_category == "not_needed":
            return result
        if result.reason_category == "credential_rate_limited":
            backoff_sec = (
                result.retry_after_seconds
                if result.retry_after_seconds is not None
                else _DEFAULT_RATE_LIMIT_BACKOFF_SECONDS
            )
            await self._emit_rate_limit_alert(
                category="credential_rate_limited",
                endpoint_category="credential_refresh",
                http_status=result.http_status if result.http_status else 429,
                backoff_seconds=backoff_sec,
            )
            return result
        if result.ok:
            message = "B 站凭证续期成功，后续评论区服务可以继续运行。"
        else:
            message = (
                f"B 站凭证续期未完成（{result.reason}）。请在受控环境重新登录或检查凭证，"
                "当前不会伪造续期成功状态。"
            )
        await self._emit_risk_alert(message)
        return result

    def _is_allowed_notification(
        self,
        notif: BiliAtNotification | BiliReplyNotification,
        self_mid: str,
        *,
        is_passerby_reply: bool = False,
    ) -> tuple[bool, str]:
        if notif.sender_mid and notif.sender_mid == self_mid:
            return False, "self_message"
        if str(notif.rpid) in self._notification_skipped:
            return False, "failure_retry_limit"
        if self.dedup_store.contains(self.platform_name, notif.rpid):
            return False, "already_processed"

        allowed_users: set[str] = set(getattr(self.cfg, "bili_allowed_user_mids", set()) or set())
        # 主动 @ 受用户白名单限制，已经归属机器人线程的路人回复不受此限制。
        if not is_passerby_reply and allowed_users and notif.sender_mid not in allowed_users:
            return False, "user_not_in_whitelist"

        allowed_videos: set[str] = set(getattr(self.cfg, "bili_allowed_video_oids", set()) or set())
        if is_passerby_reply and not allowed_videos:
            return False, "video_whitelist_empty"
        if allowed_videos:
            oid_match = str(notif.oid) in allowed_videos
            bvid_match = bool(notif.bvid) and (notif.bvid in allowed_videos)
            if not (oid_match or bvid_match):
                return False, "video_not_in_whitelist"

        return True, ""

    def _report_video_is_allowed(self, report: Any, oid: int) -> bool:
        allowed_videos: set[str] = set(getattr(self.cfg, "bili_allowed_video_oids", set()) or set())
        if not allowed_videos:
            return False
        source_id = str(getattr(report, "source_id", "") or "").strip()
        cache_key = str(getattr(report, "cache_key", "") or "").strip()
        return bool(
            str(oid) in allowed_videos or source_id in allowed_videos or cache_key in allowed_videos
        )

    def _new_public_token(self) -> ExternalMessageId:
        return f"bili-msg-{secrets.token_urlsafe(18)}"

    def _new_thread_token(self) -> ExternalMessageId:
        return f"bili-thread-{secrets.token_urlsafe(18)}"

    def _pending_meta_for_token(self, token: ExternalMessageId) -> dict[str, Any] | None:
        meta = self._pending_public_tokens.get(token)
        if meta is not None:
            return meta
        # 保持旧版调用方以原始 rpid 作为 reply_message_id 时的兼容行为，
        # 新入站消息永远使用 public_token。
        meta = self._pending_reply_meta.get(token)
        if meta is not None:
            return meta
        for key, value in self._pending_reply_meta.items():
            if str(key) == token:
                return value
        return None

    def _remember_pending_public_token(
        self,
        token: ExternalMessageId,
        meta: dict[str, Any],
    ) -> None:
        self._pending_public_tokens[token] = meta
        if len(self._pending_public_tokens) > _MAX_PENDING_REPLY_META:
            for old_key in list(self._pending_public_tokens)[
                : len(self._pending_public_tokens) // 2
            ]:
                self._pending_public_tokens.pop(old_key, None)

    def _tokens_for_notification(
        self,
        notif: BiliAtNotification | BiliReplyNotification,
        *,
        owned_ref: BiliThreadRef | None,
    ) -> tuple[ExternalMessageId, ExternalMessageId]:
        """返回 `(thread_public_token, event_message_token)`。

        - `thread_public_token` 在同一评论楼全生命周期保持唯一稳定，用作 `bilibili:thread:{public_token}`；
        - `event_message_token` 在同楼后续楼中楼回复时生成独立不透明事件键，避免被大脑按 `(session_id, message_id)` 误判重复事件。
        """
        notif_cache_key = f"video:{BILI_SOURCE_PLATFORM}:{notif.bvid}" if notif.bvid else ""
        if owned_ref is not None:
            thread_token = owned_ref.public_token
            event_token = self._new_public_token()
            meta = {
                "oid": notif.oid,
                "root": notif.root_rpid,
                "parent": notif.rpid,
                "sender_mid": notif.sender_mid,
                "cache_key": notif_cache_key or owned_ref.cache_key,
                "public_token": thread_token,
            }
            self._remember_pending_public_token(thread_token, meta)
            self._remember_pending_public_token(event_token, meta)
            return thread_token, event_token

        thread_token = self._new_public_token()
        meta = {
            "oid": notif.oid,
            "root": notif.root_rpid,
            "parent": notif.parent_rpid or notif.rpid,
            "sender_mid": notif.sender_mid,
            "cache_key": notif_cache_key,
            "public_token": thread_token,
        }
        self._remember_pending_public_token(thread_token, meta)
        return thread_token, thread_token

    async def _build_objective_display_content(
        self, notif: BiliAtNotification | BiliReplyNotification
    ) -> str:
        parts: list[str] = []
        if notif.bvid and self._video_reader is not None:
            try:
                report = await self._video_reader.read_video(
                    SourceVideoRef(BILI_SOURCE_PLATFORM, notif.bvid),
                    record_timeline=True,
                )
                author_part = f"（UP主:{report.author}）" if report.author else ""
                hooks_clean = [h.strip() for h in (report.hooks or ()) if h and h.strip()][:3]
                hooks_part = f"；关键看点: {'；'.join(hooks_clean)}" if hooks_clean else ""
                parts.append(
                    f"[视频客观摘要: 《{report.title}》{author_part}{report.summary}{hooks_part}]"
                )
            except ReadOnlyAccessError as exc:
                if exc.category in {"http_429_rate_limit", "api_429_rate_limit"}:
                    await self._emit_readonly_rate_limit_alert(
                        exc,
                        default_endpoint="video_reader",
                    )
                logger.debug("B 站评论区拉取视频摘要受限 (%s): %s", notif.bvid, exc.category)
            except Exception as exc:
                logger.debug("B 站评论区拉取视频摘要失败 (%s): %s", notif.bvid, exc)
        if not parts and notif.video_title:
            parts.append(f"[视频标题: 《{notif.video_title}》]")

        root_text = (notif.root_content or "").strip()
        parent_text = (notif.parent_content or "").strip()
        if root_text and root_text != notif.content:
            parts.append(f"[所在主评: {root_text[:120]}]")
        if parent_text and parent_text != notif.content and parent_text != root_text:
            parts.append(f"[被回复评论: {parent_text[:120]}]")

        if notif.content:
            parts.append(notif.content)
        return " ".join(parts).strip()

    def _store_pending_reply_meta(self, rpid: ExternalMessageIdInput, meta: dict[str, Any]) -> None:
        normalized_rpid = normalize_external_message_id(rpid)
        if normalized_rpid is None:
            return
        if len(self._pending_reply_meta) >= _MAX_PENDING_REPLY_META:
            drop_count = len(self._pending_reply_meta) // 2
            for old_key in list(self._pending_reply_meta.keys())[:drop_count]:
                self._pending_reply_meta.pop(old_key, None)
        self._pending_reply_meta[normalized_rpid] = meta

    async def poll_once(self) -> int:
        """执行一次公开通知轮询，所有进入核心的评论 ID 都先转换为 token。"""

        creds = self.auth.load_credentials()
        if creds is None:
            logger.warning(
                "未找到有效的 B 站小号凭证（%s），跳过本次轮询。", self.cfg.bili_credentials_path
            )
            return 0

        self_mid = creds.dede_user_id
        try:
            at_notifications = await self.client.get_at_notifications(limit=20)
        except ReadOnlyAccessError as exc:
            if exc.category in {"http_429_rate_limit", "api_429_rate_limit"}:
                await self._emit_readonly_rate_limit_alert(
                    exc,
                    default_endpoint="reply_at_notifications",
                )
                return 0
            raise
        notification_items: list[tuple[BiliAtNotification | BiliReplyNotification, bool]] = [
            (notif, False) for notif in at_notifications
        ]
        if self.comment_mode == "reply_and_at":
            get_replies = getattr(self.client, "get_reply_notifications", None)
            if get_replies is not None:
                try:
                    reply_notifications = await get_replies(limit=20)
                except ReadOnlyAccessError as exc:
                    if exc.category in {"http_429_rate_limit", "api_429_rate_limit"}:
                        await self._emit_readonly_rate_limit_alert(
                            exc,
                            default_endpoint="reply_notifications",
                        )
                        return 0
                    raise
                notification_items.extend((notif, True) for notif in reply_notifications)
        processed_count = 0
        seen_rpids: set[int] = set()

        for notif, is_reply_notification in notification_items:
            if notif.rpid in seen_rpids:
                continue
            seen_rpids.add(notif.rpid)
            owned_ref = self.thread_store.owns(notif.oid, notif.root_rpid, notif.parent_rpid)
            if is_reply_notification and owned_ref is None:
                logger.debug("跳过未归属 B 站线程的路人回复 rpid=%s", notif.rpid)
                continue
            allowed, reason = self._is_allowed_notification(
                notif,
                self_mid,
                is_passerby_reply=is_reply_notification and owned_ref is not None,
            )
            if not allowed:
                logger.debug("跳过 B 站 @ 通知 rpid=%s: %s", notif.rpid, reason)
                continue

            inbound_thread_token = (
                owned_ref.public_token if owned_ref is not None else "inbound_gate"
            )
            inbound_profile = self._derive_thread_profile(
                make_thread_session_id(self.platform_name, inbound_thread_token)
            )
            prov_res = self._evaluate_provocation(
                (notif.content, notif.parent_content, notif.root_content),
                profile=inbound_profile,
            )
            if prov_res.blocked:
                if prov_res.source == "rules":
                    try:
                        self.dedup_store.mark_processed(self.platform_name, notif.rpid)
                    except Exception as mark_exc:
                        logger.warning(
                            "B 站引战通知去重标记写入失败 (rpid=%s): %s",
                            notif.rpid,
                            type(mark_exc).__name__,
                        )
                    logger.info(
                        "跳过 B 站引战/挑衅通知 rpid=%s (score=%.2f, tags=%s)",
                        notif.rpid,
                        prov_res.score,
                        ",".join(prov_res.matched_tags),
                    )
                else:
                    logger.warning(
                        "B 站 provocation 滤镜异常 (fail-closed)，暂跳过通知 rpid=%s（不写入去重）",
                        notif.rpid,
                    )
                continue

            public_token, event_token = self._tokens_for_notification(notif, owned_ref=owned_ref)
            self._store_pending_reply_meta(
                notif.rpid,
                {
                    "oid": notif.oid,
                    "root": notif.root_rpid,
                    "parent": notif.rpid,
                    "sender_mid": notif.sender_mid,
                    "cache_key": f"video:{BILI_SOURCE_PLATFORM}:{notif.bvid}" if notif.bvid else "",
                    "public_token": public_token,
                },
            )

            try:
                display_content = await self._build_objective_display_content(notif)
                incoming = IncomingMessage(
                    platform=self.platform_name,
                    session_id=make_thread_session_id(self.platform_name, public_token),
                    target_id=public_token,
                    user_id=f"bilibili:user:{notif.sender_mid}",
                    self_id=f"bilibili:user:{self_mid}",
                    message_id=event_token,
                    nickname=notif.sender_name,
                    text=notif.content,
                    display_content=display_content,
                    is_private=False,
                    # 线程归属本身是 B 站公开互动的显式触发信号，
                    # 让核心公共门控按直接回复处理，即使路人没有输入 @。
                    is_at_bot=(not is_reply_notification) or owned_ref is not None,
                    reply_message_id=event_token,
                    created_at=notif.created_at or int(time.time()),
                )
                await self.brain.handle_incoming(incoming, self)
            except Exception as exc:
                key = str(notif.rpid)
                attempts = self._notification_failures.get(key, 0) + 1
                if attempts >= _MAX_NOTIFICATION_FAILURE_RETRIES:
                    self._notification_failures.pop(key, None)
                    self._notification_skipped.add(key)
                    try:
                        self.dedup_store.mark_processed(self.platform_name, notif.rpid)
                    except Exception as mark_exc:
                        logger.warning(
                            "B 站通知 rpid=%s 达到失败上限但无法写入跳过标记: %s",
                            notif.rpid,
                            type(mark_exc).__name__,
                        )
                    logger.warning(
                        "B 站通知 rpid=%s 连续失败 %d 次，标记跳过: %s",
                        notif.rpid,
                        _MAX_NOTIFICATION_FAILURE_RETRIES,
                        type(exc).__name__,
                    )
                else:
                    self._notification_failures[key] = attempts
                    logger.warning(
                        "B 站通知 rpid=%s 处理失败，将重试 %d/%d: %s",
                        notif.rpid,
                        attempts,
                        _MAX_NOTIFICATION_FAILURE_RETRIES,
                        type(exc).__name__,
                    )
                continue

            try:
                self.dedup_store.mark_processed(self.platform_name, notif.rpid)
            except Exception as exc:
                key = str(notif.rpid)
                attempts = self._notification_failures.get(key, 0) + 1
                if attempts >= _MAX_NOTIFICATION_FAILURE_RETRIES:
                    self._notification_failures.pop(key, None)
                    self._notification_skipped.add(key)
                    logger.warning(
                        "B 站通知 rpid=%s 去重标记连续失败，已在本进程跳过: %s",
                        notif.rpid,
                        type(exc).__name__,
                    )
                else:
                    self._notification_failures[key] = attempts
                    logger.warning(
                        "B 站通知 rpid=%s 去重标记写入失败，将重试 %d/%d: %s",
                        notif.rpid,
                        attempts,
                        _MAX_NOTIFICATION_FAILURE_RETRIES,
                        type(exc).__name__,
                    )
                continue
            self._notification_failures.pop(str(notif.rpid), None)
            processed_count += 1

        return processed_count

    @staticmethod
    def _format_rate_limit_alert(
        *,
        category: str,
        endpoint_category: str,
        http_status: int,
        backoff_seconds: int,
    ) -> str:
        safe_category = (
            category if category in _RATE_LIMIT_ADVICE_BY_CATEGORY else "http_429_rate_limit"
        )
        safe_endpoint = _ENDPOINT_SANITIZE_RE.sub(
            "_", str(endpoint_category or "").strip().lower()
        ).strip("_")
        if not safe_endpoint:
            safe_endpoint = "bili_endpoint"
        safe_status = int(http_status) if int(http_status) > 0 else 429
        safe_backoff = max(1, min(3600, int(backoff_seconds)))
        advice = _RATE_LIMIT_ADVICE_BY_CATEGORY[safe_category]
        return (
            f"【B 站限流告警】类别={safe_category} | 端点={safe_endpoint} | "
            f"HTTP={safe_status} | 退避={safe_backoff}s | 建议：{advice}"
        )

    async def _emit_rate_limit_alert(
        self,
        *,
        category: str,
        endpoint_category: str,
        http_status: int,
        backoff_seconds: int,
        now_ts: float | None = None,
    ) -> bool:
        safe_category = (
            category if category in _RATE_LIMIT_ADVICE_BY_CATEGORY else "http_429_rate_limit"
        )
        ts = float(now_ts if now_ts is not None else self._wall_clock())
        cooldown = max(0.0, float(self._rate_limit_alert_cooldown_seconds))
        last_sent = self._rate_limit_alert_last_sent_ts.get(safe_category)
        if last_sent is not None and 0.0 <= (ts - last_sent) < cooldown:
            logger.info(
                "B 站限流告警在冷却期内已合并 (category=%s, endpoint=%s, remaining=%.0fs)",
                safe_category,
                endpoint_category,
                cooldown - (ts - last_sent),
            )
            return False
        self._rate_limit_alert_last_sent_ts[safe_category] = ts
        message = self._format_rate_limit_alert(
            category=safe_category,
            endpoint_category=endpoint_category,
            http_status=http_status,
            backoff_seconds=backoff_seconds,
        )
        await self._emit_risk_alert(message)
        return True

    async def _emit_readonly_rate_limit_alert(
        self,
        exc: ReadOnlyAccessError,
        *,
        default_endpoint: str,
    ) -> int:
        backoff_sec = (
            max(1, min(3600, int(math.ceil(exc.retry_after_seconds))))
            if exc.retry_after_seconds > 0.0
            else _DEFAULT_RATE_LIMIT_BACKOFF_SECONDS
        )
        http_status = (
            int(exc.status_code)
            if exc.status_code is not None and exc.status_code > 0
            else (429 if exc.category == "http_429_rate_limit" else 200)
        )
        endpoint = exc.operation or default_endpoint
        await self._emit_rate_limit_alert(
            category=exc.category,
            endpoint_category=endpoint,
            http_status=http_status,
            backoff_seconds=backoff_sec,
        )
        return backoff_sec

    async def _emit_risk_alert(self, message: str) -> None:
        if self._on_risk_alert is None:
            return
        try:
            res = self._on_risk_alert(message)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:
            logger.warning("发送 B 站风控告警给 QQ 主人失败: %s", exc)

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        """兼容 ``ChannelAdapter`` 的统一发送入口，目标值必须是 public_token。"""
        result = await self.send_thread_reply(
            public_token=target_id,
            text=text,
            reply_message_id=reply_message_id,
            is_private=is_private,
        )
        return result.external_id if result.ok else None

    async def send_thread_reply(
        self,
        *,
        public_token: str,
        text: str,
        reply_message_id: ExternalMessageIdInput = None,
        is_private: bool = False,
    ) -> BiliSendResult:
        """通过不透明 token 恢复线程并发送评论回复（实弹模式下入队等待人工审批）。"""
        alert_message: str | None = None
        notify_message: str | None = None
        async with self._send_lock:
            self._risk_alert_message = None
            self._approval_notify_message = None
            result = await self._send_text_unlocked(
                target_id=public_token,
                text=text,
                is_private=is_private,
                reply_message_id=reply_message_id,
            )
            alert_message = self._risk_alert_message
            notify_message = self._approval_notify_message
        if notify_message:
            await self._emit_risk_alert(notify_message)
        if alert_message:
            await self._emit_risk_alert(alert_message)
        return result

    async def maybe_comment_on_browsed_video(
        self,
        report: Any,
    ) -> BiliSendResult | ExternalMessageId | None:
        """仅由 B 站专用自主浏览回调调用：演练模式记录日志，实弹模式强制入队等待人工审批。"""

        if not bool(getattr(self.cfg, "enable_bilibili_adapter", False)):
            return None
        if self.comment_mode != "reply_and_at":
            logger.debug("B 站公开互动模式未开启，跳过自主评论。")
            return None
        if (
            str(getattr(report, "source_platform", BILI_SOURCE_PLATFORM) or "")
            != BILI_SOURCE_PLATFORM
        ):
            return None
        source_id = str(getattr(report, "source_id", "") or "").strip()
        if not source_id:
            return None
        get_video_info = getattr(self.client, "get_video_info", None)
        if get_video_info is None:
            return None
        try:
            info = await get_video_info(source_id)
            oid = int(getattr(info, "aid", 0) or 0)
        except ReadOnlyAccessError as exc:
            if exc.category in {"http_429_rate_limit", "api_429_rate_limit"}:
                backoff_sec = await self._emit_readonly_rate_limit_alert(
                    exc,
                    default_endpoint="video_metadata",
                )
                status_429: Literal["http_429_rate_limit", "api_429_rate_limit"] = (
                    "http_429_rate_limit"
                    if exc.category == "http_429_rate_limit"
                    else "api_429_rate_limit"
                )
                return BiliSendResult(
                    False,
                    status_429,
                    error_category=status_429,
                    retry_after_seconds=backoff_sec,
                )
            logger.debug("自主评论读取 B 站视频 oid 受限: %s", exc.category)
            return None
        except Exception as exc:
            logger.debug("自主评论读取 B 站视频 oid 失败: %s", type(exc).__name__)
            return None
        if oid <= 0 or not self._report_video_is_allowed(report, oid):
            logger.info("自主评论跳过未授权 B 站视频 source_id=%s", source_id)
            return None

        owner_uid = str(getattr(self.cfg, "bili_owner_uid", "") or "").strip()
        get_user_name = getattr(self.client, "get_user_name", None)
        if not owner_uid or get_user_name is None:
            return None
        try:
            owner_name = await get_user_name(owner_uid)
        except ReadOnlyAccessError as exc:
            if exc.category in {"http_429_rate_limit", "api_429_rate_limit"}:
                backoff_sec = await self._emit_readonly_rate_limit_alert(
                    exc,
                    default_endpoint="public_user_name",
                )
                user_status_429: Literal["http_429_rate_limit", "api_429_rate_limit"] = (
                    "http_429_rate_limit"
                    if exc.category == "http_429_rate_limit"
                    else "api_429_rate_limit"
                )
                return BiliSendResult(
                    False,
                    user_status_429,
                    error_category=user_status_429,
                    retry_after_seconds=backoff_sec,
                )
            logger.debug("查询 B 站主人公开昵称受限: %s", exc.category)
            return None
        except Exception as exc:
            logger.debug("查询 B 站主人公开昵称失败: %s", type(exc).__name__)
            return None
        if not owner_name:
            return None

        viewpoint = str(getattr(report, "summary", "") or "").strip()
        if not viewpoint:
            viewpoint = str(getattr(report, "title", "") or "").strip()
        viewpoint = viewpoint[:110].strip()
        if not viewpoint:
            return None
        clean_text = sanitize_reply_text(
            f"@{owner_name} {viewpoint}",
            max_chars=self.max_reply_chars,
            strip_urls=True,
        )
        if not clean_text:
            return None

        allocated_public_token = self._new_thread_token()
        main_thread_sid = make_thread_session_id(self.platform_name, allocated_public_token)
        main_profile = self._derive_thread_profile(main_thread_sid)
        prov_res = self._evaluate_provocation(clean_text, profile=main_profile)
        if prov_res.blocked:
            logger.warning(
                "B 站自主主评论草稿命中 provocation 拦截 (source=%s, score=%.2f, tags=%s)，拒绝发评。",
                prov_res.source,
                prov_res.score,
                ",".join(prov_res.matched_tags),
            )
            return BiliSendResult(False, "rejected")

        notify_message: str | None = None
        async with self._send_lock:
            now_ts = self._now_wall_ts()
            gate_ok, gate_status, _, _ = self._evaluate_publish_gate(
                stage="main_precheck",
                thread_session_id=main_thread_sid,
                user_id=owner_uid,
                target_id=str(oid),
                legacy_thread_id="",
                count_thread_turn=False,
                now_ts=now_ts,
                use_dry_run_state=self.dry_run,
            )
            if not gate_ok:
                if gate_status == "missing_runtime_state":
                    return BiliSendResult(False, "rejected")
                return None
            if self.dry_run:
                self._advance_dry_run_publish_succeeded(
                    thread_session_id=main_thread_sid,
                    count_thread_turn=False,
                    now_ts=now_ts,
                )
                self.rate_limiter.record(
                    user_id=owner_uid,
                    target_id=str(oid),
                    thread_id="",
                    now_ts=float(now_ts),
                )
                self.dry_run_records.append(
                    DryRunCommentRecord(
                        oid=oid,
                        root=0,
                        parent=0,
                        sender_mid=owner_uid,
                        text=clean_text,
                        created_at=float(now_ts),
                    )
                )
                logger.info("[BILI_DRY_RUN] 拟发布自主主评论 oid=%d: %s", oid, clean_text)
                return normalize_external_message_id(900_000_000 + len(self.dry_run_records))

            cache_key = (
                str(getattr(report, "cache_key", "") or "").strip()
                or f"video:{BILI_SOURCE_PLATFORM}:{source_id}"
            )
            title_str = str(getattr(report, "title", "") or "").strip()[:40]
            target_hint = f"《{title_str}》({source_id})" if title_str else f"视频 {source_id}"
            item = self.approval_store.enqueue(
                kind="main_comment",
                oid=oid,
                root=0,
                parent=0,
                sender_mid=owner_uid,
                text=clean_text,
                cache_key=cache_key,
                target_hint=target_hint,
                public_token=allocated_public_token,
                ttl_seconds=self._approval_ttl_seconds,
                now_ts=now_ts,
            )
            if item is None:
                return BiliSendResult(False, "rejected")
            notify_message = self._format_approval_notification(item)

        if notify_message:
            await self._emit_risk_alert(notify_message)
        return BiliSendResult(False, "pending_approval")

    async def _send_text_unlocked(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> BiliSendResult:
        if is_private:
            logger.debug("B 站评论区适配器不支持私聊发送，已忽略。")
            return BiliSendResult(False, "rejected")

        clean_text = sanitize_reply_text(
            text,
            max_chars=self.max_reply_chars,
            strip_urls=True,
        )
        if not clean_text:
            return BiliSendResult(False, "rejected")

        reply_draft_profile = self._derive_thread_profile(
            make_thread_session_id(self.platform_name, "reply_draft_gate")
        )
        prov_res = self._evaluate_provocation(clean_text, profile=reply_draft_profile)
        if prov_res.blocked:
            logger.warning(
                "B 站回复草稿命中 provocation 拦截 (source=%s, score=%.2f, tags=%s)，拒绝发评。",
                prov_res.source,
                prov_res.score,
                ",".join(prov_res.matched_tags),
            )
            return BiliSendResult(False, "rejected")

        now_ts = self._now_wall_ts()
        breaker_open, rem = self._is_breaker_currently_open(now_ts)
        if breaker_open:
            logger.warning(
                "B 站写通道处于风控熔断只读期（剩余 %.0fs），拦截本次发评 (target=%s)。",
                rem,
                target_id,
            )
            return BiliSendResult(False, "breaker_open")

        normalized_reply_id = normalize_external_message_id(reply_message_id)
        token = normalize_external_message_id(target_id) or ""
        has_direct_public_token = bool(token and token in self._pending_public_tokens)
        meta = (
            (
                self._pending_meta_for_token(normalized_reply_id or "")
                if normalized_reply_id
                else None
            )
            or self._pending_meta_for_token(token)
            or {}
        )
        ref = self.thread_store.resolve_public_token(token)
        if ref is None and normalized_reply_id:
            ref = self.thread_store.resolve_public_token(normalized_reply_id)

        if ref is not None:
            resolved_public_token = ref.public_token
        elif str(meta.get("public_token") or "").strip():
            resolved_public_token = str(meta["public_token"]).strip()
        elif has_direct_public_token:
            resolved_public_token = token
        else:
            resolved_public_token = self._new_thread_token()

        if ref is not None:
            oid = ref.oid
            root = ref.root_rpid
            try:
                parent = int(meta.get("parent") or ref.parent_rpid)
            except (TypeError, ValueError):
                parent = ref.parent_rpid
        else:
            if not meta:
                logger.warning("未找到 B 站公开线程 token，取消发评。")
                return BiliSendResult(False, "rejected")
            try:
                oid = int(meta.get("oid") or target_id)
            except (TypeError, ValueError):
                logger.warning("无效的 B 站公开线程 token，取消发评。")
                return BiliSendResult(False, "rejected")
            try:
                root = int(meta.get("root") or normalized_reply_id or 0)
                parent = int(meta.get("parent") or normalized_reply_id or 0)
            except (TypeError, ValueError):
                logger.warning("无效的 B 站评论线程，取消发评。")
                return BiliSendResult(False, "rejected")
        sender_mid = str(meta.get("sender_mid") or "")
        thread_session_id = make_thread_session_id(self.platform_name, resolved_public_token)
        legacy_thread_id = str(root) if root > 0 else ""

        gate_ok, gate_status, gate_reason, core_dec = self._evaluate_publish_gate(
            stage="reply_precheck",
            thread_session_id=thread_session_id,
            user_id=sender_mid,
            target_id=str(oid),
            legacy_thread_id=legacy_thread_id,
            count_thread_turn=True,
            now_ts=now_ts,
            use_dry_run_state=self.dry_run,
        )
        if not gate_ok:
            if gate_status == "breaker_open":
                return BiliSendResult(False, "breaker_open")
            if gate_status == "missing_runtime_state":
                return BiliSendResult(False, "rejected")
            logger.info(
                "B 站发评被限流器拦截 (oid=%d, reason=%s, retry_after=%ds)。",
                oid,
                gate_reason,
                core_dec.retry_after_seconds,
            )
            return BiliSendResult(False, "rate_limited")

        # 演练模式：完整走完拉取→看视频→LLM→清洗→限流，但绝不调用发评 API，也绝不写入 outbound_intents
        if self.dry_run:
            self._advance_dry_run_publish_succeeded(
                thread_session_id=thread_session_id,
                count_thread_turn=True,
                now_ts=now_ts,
            )
            self.rate_limiter.record(
                user_id=sender_mid,
                target_id=str(oid),
                thread_id=legacy_thread_id,
                now_ts=float(now_ts),
            )
            rec = DryRunCommentRecord(
                oid=oid,
                root=root,
                parent=parent,
                sender_mid=sender_mid,
                text=clean_text,
                created_at=float(now_ts),
            )
            self.dry_run_records.append(rec)
            if reply_message_id is not None:
                self._pending_reply_meta.pop(normalized_reply_id or "", None)
                self._pending_public_tokens.pop(normalized_reply_id or "", None)
            self._pending_public_tokens.pop(token, None)
            logger.info(
                "[BILI_DRY_RUN] 拟回复 B 站评论 oid=%d root=%d parent=%d user=%s: %s",
                oid,
                root,
                parent,
                sender_mid,
                clean_text,
            )
            return BiliSendResult(
                True,
                "dry_run",
                normalize_external_message_id(900_000_000 + len(self.dry_run_records)),
            )

        # BILI_DRY_RUN=false 时强制经过人工审批队列（只 check 限流，不 record、不直接调用 post_comment）
        cache_key = str(meta.get("cache_key") or "").strip()
        if not cache_key and meta.get("bvid"):
            cache_key = f"video:{BILI_SOURCE_PLATFORM}:{meta.get('bvid', '')}"
        if not cache_key and ref is not None:
            cache_key = ref.cache_key
        if not cache_key:
            cache_key = f"bili:oid:{oid}"

        item = self.approval_store.enqueue(
            kind="reply",
            oid=oid,
            root=root,
            parent=parent,
            sender_mid=sender_mid,
            text=clean_text,
            cache_key=cache_key,
            target_hint=self._build_reply_target_hint(cache_key),
            public_token=resolved_public_token,
            ttl_seconds=self._approval_ttl_seconds,
            now_ts=now_ts,
        )
        if item is None:
            return BiliSendResult(False, "rejected")

        if reply_message_id is not None:
            self._pending_reply_meta.pop(normalized_reply_id or "", None)
            self._pending_public_tokens.pop(normalized_reply_id or "", None)
        self._pending_public_tokens.pop(token, None)
        self._approval_notify_message = self._format_approval_notification(item)
        return BiliSendResult(False, "pending_approval")

    def list_pending_approvals(self, *, now_ts: int | None = None) -> list[BiliApprovalItem]:
        """列出当前未过期的全部待审评论草稿（读取时惰性更新过期项）。"""
        return self.approval_store.list_pending(now_ts=now_ts)

    def reject_pending_comment(
        self,
        approval_id: str,
        *,
        now_ts: int | None = None,
    ) -> BiliApprovalActionResult:
        """拒绝并丢弃一条待审评论草稿。"""
        existing = self.approval_store.get(approval_id, now_ts=now_ts)
        if existing is None:
            return BiliApprovalActionResult(
                ok=False,
                status="not_found",
                approval_id=str(approval_id or "").strip().upper(),
            )
        if existing.status == "expired":
            return BiliApprovalActionResult(
                ok=False,
                status="expired",
                approval_id=existing.approval_id,
                item_status="expired",
            )
        if existing.status != "pending":
            return BiliApprovalActionResult(
                ok=False,
                status="already_processed",
                approval_id=existing.approval_id,
                item_status=existing.status,
            )
        rejected = self.approval_store.reject(existing.approval_id, now_ts=now_ts)
        if rejected is None:
            return BiliApprovalActionResult(
                ok=False,
                status="failed",
                approval_id=existing.approval_id,
                item_status="pending",
            )
        return BiliApprovalActionResult(
            ok=True,
            status="rejected",
            approval_id=rejected.approval_id,
            item_status="rejected",
        )

    def _resolve_approval_public_token(self, item: BiliApprovalItem) -> str:
        if item.public_token:
            return item.public_token
        if item.root > 0:
            owned = self.thread_store.owns(item.oid, item.root, item.parent)
            if owned is not None and owned.public_token:
                return owned.public_token
        return self._new_thread_token()

    async def approve_pending_comment(
        self,
        approval_id: str,
        *,
        now_ts: int | None = None,
    ) -> BiliApprovalActionResult:
        """在 `_send_lock` 内按「状态校验 -> 风控与限流放行 -> 预占 outbound_intents -> 发评 -> 原子写回运行态」发布评论。"""
        alert_message: str | None = None
        rate_limit_alert_payload: tuple[str, str, int, int, float] | None = None
        fail_status: Literal[
            "http_412",
            "http_429_rate_limit",
            "api_429_rate_limit",
            "network_error",
            "failed",
        ] = "failed"
        fail_error_category: str = ""
        fail_retry_after: int | None = None
        async with self._send_lock:
            self._risk_alert_message = None
            ts = int(now_ts if now_ts is not None else self._now_wall_ts())
            local_date = self._local_date_for(ts)
            item = self.approval_store.get(approval_id, now_ts=ts)
            if item is None:
                return BiliApprovalActionResult(
                    ok=False,
                    status="not_found",
                    approval_id=str(approval_id or "").strip().upper(),
                )
            if item.status == "expired":
                return BiliApprovalActionResult(
                    ok=False,
                    status="expired",
                    approval_id=item.approval_id,
                    item_status="expired",
                )
            if item.status != "pending":
                return BiliApprovalActionResult(
                    ok=False,
                    status="already_processed",
                    approval_id=item.approval_id,
                    item_status=item.status,
                )

            resolved_public_token = self._resolve_approval_public_token(item)
            thread_session_id = make_thread_session_id(self.platform_name, resolved_public_token)
            profile = self._derive_thread_profile(thread_session_id)
            count_thread_turn = item.kind == "reply"
            thread_id = str(item.root) if (item.kind == "reply" and item.root > 0) else ""

            # 审批时熔断已打开或限流未通过：不预占 outbound_intents、不调用 post_comment，保留 pending 可稍后重试
            gate_ok, gate_status, _, _ = self._evaluate_publish_gate(
                stage="approve",
                thread_session_id=thread_session_id,
                user_id=item.sender_mid,
                target_id=str(item.oid),
                legacy_thread_id=thread_id,
                count_thread_turn=count_thread_turn,
                now_ts=ts,
            )
            if not gate_ok:
                if gate_status == "missing_runtime_state":
                    return BiliApprovalActionResult(
                        ok=False,
                        status="failed",
                        approval_id=item.approval_id,
                        item_status="pending",
                    )
                return BiliApprovalActionResult(
                    ok=False,
                    status="breaker_open" if gate_status == "breaker_open" else "rate_limited",
                    approval_id=item.approval_id,
                    item_status="pending",
                )

            low, high = self._send_delay_range
            if high > 0:
                await asyncio.sleep(random.uniform(low, high) if high > low else low)

            intent_key = f"bili_approval:{item.approval_id}"
            intent_claimed = False
            if not self.dry_run:
                if self.runtime_state_repo is None:
                    logger.warning(
                        "B 站实弹模式缺少持久化 runtime_state_repo，跳过发评 (id=%s)",
                        item.approval_id,
                    )
                    return BiliApprovalActionResult(
                        ok=False,
                        status="failed",
                        approval_id=item.approval_id,
                        item_status="pending",
                    )
                else:
                    claim = self.runtime_state_repo.claim_outbound_intent(
                        intent_key=intent_key,
                        platform=self.platform_name,
                        session_id=thread_session_id,
                        now_ts=ts,
                    )
                    if not claim.claimed:
                        logger.warning(
                            "B 站出站幂等拦截重复预占 (id=%s, existing_status=%s)",
                            item.approval_id,
                            claim.intent.status.value,
                        )
                        self.approval_store.mark_failed(
                            item.approval_id,
                            reason="crash_uncertain",
                            now_ts=ts,
                        )
                        return BiliApprovalActionResult(
                            ok=False,
                            status="already_processed",
                            approval_id=item.approval_id,
                            item_status="failed",
                        )
                    intent_claimed = True

            try:
                res = await self.client.post_comment(
                    oid=item.oid,
                    message=item.text,
                    root=item.root,
                    parent=item.parent,
                )
            except Exception as exc:
                logger.warning(
                    "B 站审批发评网络异常 (id=%s, oid=%d, error=%s)",
                    item.approval_id,
                    item.oid,
                    type(exc).__name__,
                )
                global_state, thread_state = self._load_risk_states(thread_session_id)
                was_breaker_open = global_state.breaker_open_until_ts > ts
                next_global, next_thread, exc_dec = reduce_risk_state(
                    global_state,
                    thread_state=thread_state,
                    profile=profile,
                    event=RuntimeEvent(
                        kind=RuntimeEventKind.PUBLISH_FAILED,
                        reason=type(exc).__name__,
                        count_thread_turn=count_thread_turn,
                    ),
                    config=self._risk_config,
                    now_wall_ts=ts,
                    local_date=local_date,
                )
                self._save_risk_states(next_global, next_thread, now_ts=ts)
                if intent_claimed and self.runtime_state_repo is not None:
                    self.runtime_state_repo.mark_outbound_failed(
                        intent_key,
                        error_category="network_error",
                        now_ts=ts,
                    )
                self._mirror_circuit_breaker_from_state(next_global, now_wall_ts=ts)
                exc_tripped = bool(exc_dec.breaker_open and not was_breaker_open)
                if exc_tripped:
                    self._risk_alert_message = (
                        f"【B 站外设风控熔断告警】发评接口连续网络异常（{type(exc).__name__}），"
                        "已自动将 B 站写通道切换为 6 小时只读模式，QQ 主通道不受影响。"
                    )
                    alert_message = self._risk_alert_message
                self.approval_store.mark_failed(
                    item.approval_id,
                    reason=type(exc).__name__,
                    now_ts=ts,
                )
                if alert_message:
                    await self._emit_risk_alert(alert_message)
                return BiliApprovalActionResult(
                    ok=False,
                    status="network_error",
                    approval_id=item.approval_id,
                    item_status="failed",
                )

            is_rate_limited_429 = bool(
                res.rate_limited or res.http_status == 429 or res.code == 429
            )
            is_success = bool(
                res.ok
                and not is_rate_limited_429
                and (res.rpid if item.kind == "main_comment" else True)
            )
            if is_success:
                global_state, thread_state = self._load_risk_states(thread_session_id)
                next_global, next_thread, _ = reduce_risk_state(
                    global_state,
                    thread_state=thread_state,
                    profile=profile,
                    event=RuntimeEvent(
                        kind=RuntimeEventKind.PUBLISH_SUCCEEDED,
                        count_thread_turn=count_thread_turn,
                    ),
                    config=self._risk_config,
                    now_wall_ts=ts,
                    local_date=local_date,
                )
                self._save_risk_states(next_global, next_thread, now_ts=ts)
                bot_rpid = int(res.rpid or 0)
                external_ref = normalize_external_message_id(res.rpid or 1)
                if intent_claimed and self.runtime_state_repo is not None:
                    self.runtime_state_repo.mark_outbound_sent(
                        intent_key,
                        external_ref=external_ref,
                        now_ts=ts,
                    )
                self._mirror_circuit_breaker_from_state(next_global, now_wall_ts=ts)
                self.rate_limiter.record(
                    user_id=item.sender_mid,
                    target_id=str(item.oid),
                    thread_id=thread_id,
                    now_ts=float(ts),
                )
                if item.kind == "main_comment":
                    ref = self.thread_store.register(
                        oid=item.oid,
                        bot_rpid=bot_rpid,
                        root_rpid=bot_rpid,
                        parent_rpid=bot_rpid,
                        cache_key=item.cache_key or f"bili:oid:{item.oid}",
                        public_token=resolved_public_token,
                    )
                    if ref is None:
                        logger.warning(
                            "B 站主评论成功但线程归属无法落盘 oid=%d rpid=%s",
                            item.oid,
                            res.rpid,
                        )
                else:
                    self._register_reply_thread(
                        meta={"cache_key": item.cache_key},
                        oid=item.oid,
                        root_rpid=item.root,
                        bot_rpid=bot_rpid,
                        public_token=resolved_public_token,
                    )
                self.approval_store.mark_sent(
                    item.approval_id,
                    sent_rpid=bot_rpid,
                    now_ts=ts,
                )
                return BiliApprovalActionResult(
                    ok=True,
                    status="sent",
                    approval_id=item.approval_id,
                    item_status="sent",
                    external_id=external_ref,
                )

            if is_rate_limited_429:
                rate_limit_status: Literal["http_429_rate_limit", "api_429_rate_limit"] = (
                    "http_429_rate_limit"
                    if (res.http_status == 429 or res.error_category == "http_429_rate_limit")
                    else "api_429_rate_limit"
                )
                rl_http_status = (
                    429
                    if rate_limit_status == "http_429_rate_limit"
                    else (int(res.http_status) if res.http_status > 0 else 200)
                )
                rl_backoff_sec = (
                    max(1, min(3600, int(res.retry_after_seconds)))
                    if res.retry_after_seconds is not None
                    else _DEFAULT_RATE_LIMIT_BACKOFF_SECONDS
                )
                if intent_claimed and self.runtime_state_repo is not None:
                    self.runtime_state_repo.mark_outbound_failed(
                        intent_key,
                        error_category=rate_limit_status,
                        now_ts=ts,
                    )
                self.approval_store.mark_failed(
                    item.approval_id,
                    reason=rate_limit_status,
                    now_ts=ts,
                )
                logger.warning(
                    "B 站发评触发限流 (oid=%d, category=%s, http=%d, backoff=%ds)，"
                    "不推进发送状态、不触发 412 熔断。",
                    item.oid,
                    rate_limit_status,
                    rl_http_status,
                    rl_backoff_sec,
                )
                fail_status = rate_limit_status
                fail_error_category = rate_limit_status
                fail_retry_after = rl_backoff_sec
                rate_limit_alert_payload = (
                    rate_limit_status,
                    "comment_post",
                    rl_http_status,
                    rl_backoff_sec,
                    float(ts),
                )
            else:
                err_code = res.http_status if res.http_status == 412 else res.code
                err_code_str = str(err_code)
                if res.http_status == 412:
                    fail_status = "http_412"
                    error_category = "http_412"
                elif res.http_status >= 500 or res.code == 599:
                    fail_status = "network_error"
                    error_category = "network_error"
                else:
                    fail_status = "failed"
                    error_category = f"api_code_{res.code}" if res.code else "api_failed"
                fail_error_category = error_category

                ev_kind = (
                    RuntimeEventKind.RISK_BLOCKED
                    if err_code_str in self._risk_config.risk_error_codes
                    else RuntimeEventKind.PUBLISH_FAILED
                )
                fail_reason_str = f"http={res.http_status} code={res.code} msg={res.message}"
                global_state, thread_state = self._load_risk_states(thread_session_id)
                was_breaker_open = global_state.breaker_open_until_ts > ts
                next_global, next_thread, fail_dec = reduce_risk_state(
                    global_state,
                    thread_state=thread_state,
                    profile=profile,
                    event=RuntimeEvent(
                        kind=ev_kind,
                        reason=fail_reason_str,
                        error_code=err_code_str,
                        count_thread_turn=count_thread_turn,
                    ),
                    config=self._risk_config,
                    now_wall_ts=ts,
                    local_date=local_date,
                )
                self._save_risk_states(next_global, next_thread, now_ts=ts)
                if intent_claimed and self.runtime_state_repo is not None:
                    self.runtime_state_repo.mark_outbound_failed(
                        intent_key,
                        error_category=error_category,
                        now_ts=ts,
                    )
                self._mirror_circuit_breaker_from_state(next_global, now_wall_ts=ts)
                tripped = bool(
                    fail_dec.breaker_open
                    and (not was_breaker_open or ev_kind is RuntimeEventKind.RISK_BLOCKED)
                )
                logger.warning(
                    "B 站发评失败 (oid=%d, http=%d, code=%d, msg=%s, tripped=%s)",
                    item.oid,
                    res.http_status,
                    res.code,
                    res.message,
                    tripped,
                )
                if tripped:
                    self._risk_alert_message = (
                        f"【B 站外设风控熔断告警】发评接口返回异常（HTTP {res.http_status} / code={res.code} / {res.message}），"
                        "已自动将 B 站写通道切换为 6 小时只读模式，QQ 主通道不受影响。"
                    )
                self.approval_store.mark_failed(
                    item.approval_id,
                    reason=f"http={res.http_status} code={res.code}",
                    now_ts=ts,
                )
                alert_message = self._risk_alert_message

        if rate_limit_alert_payload is not None:
            rl_cat, rl_ep, rl_http, rl_backoff, rl_ts = rate_limit_alert_payload
            await self._emit_rate_limit_alert(
                category=rl_cat,
                endpoint_category=rl_ep,
                http_status=rl_http,
                backoff_seconds=rl_backoff,
                now_ts=rl_ts,
            )
        if alert_message:
            await self._emit_risk_alert(alert_message)
        return BiliApprovalActionResult(
            ok=False,
            status=fail_status,
            approval_id=item.approval_id,
            item_status="failed",
            error_category=fail_error_category,
            retry_after_seconds=fail_retry_after,
        )

    def _register_reply_thread(
        self,
        *,
        meta: dict[str, Any],
        oid: int,
        root_rpid: int,
        bot_rpid: int,
        public_token: str = "",
    ) -> None:
        """登记用户首次 @ 后生成的机器人回复，使后续楼中楼复用同一 public_token 继续对话。"""
        if bot_rpid <= 0:
            return
        cache_key = str(meta.get("cache_key") or "").strip()
        if not cache_key:
            cache_key = (
                f"video:{BILI_SOURCE_PLATFORM}:{meta.get('bvid', '')}" if meta.get("bvid") else ""
            )
        if not cache_key:
            cache_key = f"bili:oid:{oid}"
        token_clean = str(public_token or meta.get("public_token") or "").strip() or None
        ref = self.thread_store.register(
            oid=oid,
            bot_rpid=bot_rpid,
            root_rpid=root_rpid or bot_rpid,
            parent_rpid=bot_rpid,
            cache_key=cache_key,
            public_token=token_clean,
        )
        if ref is None:
            logger.warning("B 站回复成功但线程归属无法落盘 oid=%d rpid=%d", oid, bot_rpid)

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
    ) -> ExternalMessageId | None:
        # B 站评论区暂不支持机器人直接发图，静默忽略
        return None

    async def run_forever(self) -> None:
        logger.info(
            "B 站评论区外设已启动（mode=%s, dry_run=%s, 凭证=%s）",
            self.comment_mode,
            self.dry_run,
            self.cfg.bili_credentials_path,
        )
        await self.polling_runner.run_forever(stop_event=self._stop_event)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_event.set()
        async with self._send_lock:
            await self.client.aclose()
        self.thread_store.close()
        self.approval_store.close()
