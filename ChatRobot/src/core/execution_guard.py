"""AI 工具执行能力门禁与 `ExecutionRequest` 8 步统一检查链。

职责与边界：
- 显式切开「模型候选工具调用意图」与「真实外部副作用」；
- 以不可变 `ToolPolicySpec` 为唯一权威真相源，锁定现有 5 个 AI Function Calling 工具的
  能力分类、允许平台、副作用标记与参数强 Schema 规则，杜绝调用方伪造 `has_side_effect=False`
  或篡改 `capability` 绕过门禁；
- `ExecutionGuard.execute()` 严格串行执行 8 步检查链（会话范围 → 平台范围 → 能力与策略权威比对
  → 目标白名单防越权 → 额度与冷却 → 参数强 Schema 校验清洗 → 权威副作用 `outbound_intents` 预占
  → 受控执行与脱敏结果），任何配置损坏、未知工具、越权目标或缺失仓储一律 fail-closed；
- 仅依赖 `core/` 内部契约与标准库，严禁导入 `adapters/`、`integrations/` 或 `tools/`。
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal

from core.identifiers import (
    SessionId,
    UserId,
    extract_platform,
    make_user_id,
    normalize_session_id,
    normalize_user_id,
)
from core.protocol import (
    ChannelProfile,
    ExecutionResult,
    InteractionMode,
    MemoryReadScope,
    SessionScope,
)

logger = logging.getLogger(__name__)

_EXPECTED_ARG_TYPES: frozenset[str] = frozenset({"str", "int", "bool"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_PATH_TRAVERSAL_RE = re.compile(
    r"(?:^|[/\\])\.\.(?:[/\\]|$)|%2e%2e|^[A-Za-z]:[/\\]",
    re.IGNORECASE,
)
_TARGET_INJECTION_RE = re.compile(r"[;|&`$<>\"'\r\n\t]")
_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b(cookie|set-cookie|authorization|bearer|api[_-]?key|secret|password|"
    r"access[_-]?token|refresh[_-]?token|sessdata)\s*([:=])\s*[^\s;,\"']+"
)
_MAX_TRACKED_STATE_ENTRIES: int = 2048
_MAX_ERROR_CHARS: int = 120


class ToolCapability(StrEnum):
    """受 `ExecutionGuard` 管控的 AI Function Calling 工具能力分类枚举。"""

    READ_MEMORY = "read_memory"
    MUTATE_STATE = "mutate_state"
    SEND_STICKER = "send_sticker"


@dataclass(frozen=True)
class ArgRule:
    """单个工具参数的强 Schema 校验与目标字段规则。"""

    name: str
    required: bool = False
    expected_type: Literal["str", "int", "bool"] = "str"
    max_length: int = 200
    allowed_values: frozenset[str] = frozenset()
    is_target_field: bool = False


@dataclass(frozen=True)
class ToolPolicySpec:
    """单个 AI 工具的权威策略定义（唯一真相源）。"""

    tool_name: str
    capability: ToolCapability
    allowed_platforms: frozenset[str] = frozenset({"qq"})
    allow_public_channel: bool = False
    has_side_effect: bool = False
    max_calls_per_turn: int = 2
    cooldown_seconds: float = 0.0
    arg_rules: tuple[ArgRule, ...] = ()


DEFAULT_TOOL_POLICIES: Mapping[str, ToolPolicySpec] = MappingProxyType(
    {
        "recall_member": ToolPolicySpec(
            tool_name="recall_member",
            capability=ToolCapability.READ_MEMORY,
            allowed_platforms=frozenset({"qq"}),
            allow_public_channel=False,
            has_side_effect=False,
            max_calls_per_turn=2,
            cooldown_seconds=0.0,
            arg_rules=(
                ArgRule(name="nickname", required=True, expected_type="str", max_length=64),
            ),
        ),
        "search_memory": ToolPolicySpec(
            tool_name="search_memory",
            capability=ToolCapability.READ_MEMORY,
            allowed_platforms=frozenset({"qq"}),
            allow_public_channel=False,
            has_side_effect=False,
            max_calls_per_turn=2,
            cooldown_seconds=0.0,
            arg_rules=(
                ArgRule(name="query", required=True, expected_type="str", max_length=200),
                ArgRule(
                    name="scope",
                    required=False,
                    expected_type="str",
                    max_length=16,
                    allowed_values=frozenset({"group", "owner", "self"}),
                ),
            ),
        ),
        "search_knowledge": ToolPolicySpec(
            tool_name="search_knowledge",
            capability=ToolCapability.READ_MEMORY,
            allowed_platforms=frozenset({"qq"}),
            allow_public_channel=False,
            has_side_effect=False,
            max_calls_per_turn=2,
            cooldown_seconds=0.0,
            arg_rules=(ArgRule(name="query", required=True, expected_type="str", max_length=200),),
        ),
        "feed_bot": ToolPolicySpec(
            tool_name="feed_bot",
            capability=ToolCapability.MUTATE_STATE,
            allowed_platforms=frozenset({"qq"}),
            allow_public_channel=False,
            has_side_effect=True,
            max_calls_per_turn=2,
            cooldown_seconds=0.0,
            arg_rules=(
                ArgRule(name="food_name", required=True, expected_type="str", max_length=32),
                ArgRule(name="comment", required=False, expected_type="str", max_length=80),
            ),
        ),
        "trigger_action_sticker": ToolPolicySpec(
            tool_name="trigger_action_sticker",
            capability=ToolCapability.SEND_STICKER,
            allowed_platforms=frozenset({"qq"}),
            allow_public_channel=False,
            has_side_effect=True,
            max_calls_per_turn=2,
            cooldown_seconds=0.0,
            arg_rules=(
                ArgRule(name="action_name", required=True, expected_type="str", max_length=32),
                ArgRule(
                    name="target_qq",
                    required=False,
                    expected_type="str",
                    max_length=64,
                    is_target_field=True,
                ),
                ArgRule(name="comment", required=False, expected_type="str", max_length=80),
            ),
        ),
    }
)


def _deep_freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _deep_freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_deep_freeze(item) for item in value)
    if isinstance(value, set):
        return frozenset(_deep_freeze(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_deep_freeze(item) for item in value)
    return value


def _sanitize_error_text(raw: Any, *, max_chars: int = _MAX_ERROR_CHARS) -> str:
    text = _CONTROL_CHARS_RE.sub(" ", str(raw or "")).replace("\r", " ").replace("\n", " ").strip()
    if not text:
        return "unknown_error"
    redacted = _SENSITIVE_KV_RE.sub(r"\1\2[REDACTED]", text)
    return redacted[:max_chars]


@dataclass(frozen=True)
class ExecutionRequest:
    """不可变工具执行请求，显式封装上下文边界、能力声明、深层冻结参数与幂等键。"""

    request_id: str
    tool_name: str
    capability: ToolCapability
    scope: SessionScope
    channel_profile: ChannelProfile
    actor_user_id: UserId
    target_session_id: SessionId
    target_user_ids: tuple[UserId, ...] = ()
    sanitized_args: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    has_side_effect: bool = False
    idempotency_key: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "request_id", str(self.request_id or "").strip())
        object.__setattr__(self, "tool_name", str(self.tool_name or "").strip())
        object.__setattr__(self, "target_user_ids", tuple(self.target_user_ids))
        raw_args = self.sanitized_args if isinstance(self.sanitized_args, Mapping) else {}
        object.__setattr__(self, "sanitized_args", _deep_freeze(raw_args))
        object.__setattr__(self, "idempotency_key", str(self.idempotency_key or "").strip())


def _is_valid_policy_spec(key: str, spec: Any) -> bool:
    if not isinstance(spec, ToolPolicySpec):
        return False
    if not isinstance(spec.tool_name, str) or not spec.tool_name.strip() or spec.tool_name != key:
        return False
    if not isinstance(spec.capability, ToolCapability):
        return False
    if not isinstance(spec.allowed_platforms, (set, frozenset)) or not spec.allowed_platforms:
        return False
    if any(not isinstance(p, str) or not p.strip() for p in spec.allowed_platforms):
        return False
    if not isinstance(spec.allow_public_channel, bool):
        return False
    if not isinstance(spec.has_side_effect, bool):
        return False
    if isinstance(spec.max_calls_per_turn, bool) or not isinstance(spec.max_calls_per_turn, int):
        return False
    if spec.max_calls_per_turn < 1:
        return False
    if isinstance(spec.cooldown_seconds, bool) or not isinstance(
        spec.cooldown_seconds, (int, float)
    ):
        return False
    if not math.isfinite(spec.cooldown_seconds) or spec.cooldown_seconds < 0.0:
        return False
    if not isinstance(spec.arg_rules, tuple):
        return False
    seen_names: set[str] = set()
    for rule in spec.arg_rules:
        if not isinstance(rule, ArgRule):
            return False
        if not isinstance(rule.name, str) or not rule.name.strip() or rule.name in seen_names:
            return False
        seen_names.add(rule.name)
        if not isinstance(rule.required, bool) or not isinstance(rule.is_target_field, bool):
            return False
        if rule.expected_type not in _EXPECTED_ARG_TYPES:
            return False
        if isinstance(rule.max_length, bool) or not isinstance(rule.max_length, int):
            return False
        if rule.max_length < 0:
            return False
        if not isinstance(rule.allowed_values, (set, frozenset)):
            return False
        if any(not isinstance(v, str) for v in rule.allowed_values):
            return False
    return True


def _validate_policy_table(policies: Any) -> bool:
    if not isinstance(policies, Mapping) or not policies:
        return False
    for key, spec in policies.items():
        if not isinstance(key, str) or not _is_valid_policy_spec(key, spec):
            return False
    return True


class ExecutionGuard:
    """AI Function Calling 工具统一 8 步能力与副作用门禁。"""

    def __init__(
        self,
        *,
        policies: Mapping[str, ToolPolicySpec] | None = DEFAULT_TOOL_POLICIES,
        outbound_intents: Any | None = None,
        max_calls_per_turn: int = 2,
        cooldown_seconds: float = 3.0,
        allowed_groups: Iterable[SessionId] | None = None,
        allowed_private_users: Iterable[UserId] | None = None,
        is_muted: Callable[[SessionId], bool] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._policies: Any = (
            MappingProxyType(dict(policies)) if isinstance(policies, Mapping) else policies
        )
        self._outbound_intents = outbound_intents
        self._max_calls_per_turn = max(1, min(5, int(max_calls_per_turn)))
        self._cooldown_seconds = max(0.0, min(60.0, float(cooldown_seconds)))
        self._allowed_groups: frozenset[SessionId] | None = (
            frozenset(
                normalize_session_id(g, is_private=False) for g in allowed_groups if str(g).strip()
            )
            if allowed_groups is not None
            else None
        )
        self._allowed_private_users: frozenset[UserId] | None = (
            frozenset(normalize_user_id(u) for u in allowed_private_users if str(u).strip())
            if allowed_private_users is not None
            else None
        )
        self._is_muted = is_muted
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._state_lock = threading.Lock()
        self._turn_total_counts: dict[tuple[SessionId, str], int] = {}
        self._turn_tool_counts: dict[tuple[SessionId, str, str], int] = {}
        self._last_side_effect_ts: dict[tuple[SessionId, str], float] = {}

    def update_config(
        self,
        *,
        max_calls_per_turn: int | None = None,
        cooldown_seconds: float | None = None,
        allowed_groups: Iterable[SessionId] | None = None,
        allowed_private_users: Iterable[UserId] | None = None,
    ) -> None:
        """热重载更新额度、冷却与白名单边界。"""
        if max_calls_per_turn is not None:
            self._max_calls_per_turn = max(1, min(5, int(max_calls_per_turn)))
        if cooldown_seconds is not None:
            self._cooldown_seconds = max(0.0, min(60.0, float(cooldown_seconds)))
        if allowed_groups is not None:
            self._allowed_groups = frozenset(
                normalize_session_id(g, is_private=False) for g in allowed_groups if str(g).strip()
            )
        if allowed_private_users is not None:
            self._allowed_private_users = frozenset(
                normalize_user_id(u) for u in allowed_private_users if str(u).strip()
            )

    def build_request(
        self,
        *,
        tool_name: str,
        args: Mapping[str, Any] | None,
        scope: SessionScope,
        channel_profile: ChannelProfile,
        actor_user_id: UserId,
        target_session_id: SessionId | None = None,
        target_user_ids: Sequence[UserId] = (),
        request_id: str = "",
        idempotency_key: str = "",
    ) -> ExecutionRequest:
        """依据 `ToolPolicySpec` 权威派生 `capability` 与 `has_side_effect`，构造不可变请求。"""
        clean_tool = str(tool_name or "").strip()
        req_id = str(request_id or "").strip() or uuid.uuid4().hex
        policy: ToolPolicySpec | None = (
            self._policies.get(clean_tool)
            if isinstance(self._policies, Mapping) and clean_tool in self._policies
            else None
        )
        valid_policy = policy is not None and _is_valid_policy_spec(clean_tool, policy)
        capability = (
            policy.capability if valid_policy and policy is not None else ToolCapability.READ_MEMORY
        )
        has_side_effect = policy.has_side_effect if valid_policy and policy is not None else False
        resolved_key = str(idempotency_key or "").strip()
        if not resolved_key and has_side_effect:
            platform = (scope.platform or "qq").strip().lower() or "qq"
            resolved_key = f"tool:{platform}:{clean_tool}:{req_id}"

        return ExecutionRequest(
            request_id=req_id,
            tool_name=clean_tool,
            capability=capability,
            scope=scope,
            channel_profile=channel_profile,
            actor_user_id=actor_user_id,
            target_session_id=(
                target_session_id if target_session_id is not None else scope.session_id
            ),
            target_user_ids=tuple(target_user_ids),
            sanitized_args=args if isinstance(args, Mapping) else {},
            has_side_effect=has_side_effect,
            idempotency_key=resolved_key,
        )

    def _is_session_muted(self, session_id: SessionId, ctx: Any, is_muted: bool | None) -> bool:
        if is_muted is not None:
            return bool(is_muted)
        if self._is_muted is not None:
            try:
                if self._is_muted(session_id):
                    return True
            except Exception:
                return True
        ctx_muted = getattr(ctx, "is_muted", None)
        if callable(ctx_muted):
            try:
                if ctx_muted(session_id):
                    return True
            except Exception:
                return True
        return False

    @staticmethod
    def _is_public_channel(scope: SessionScope, channel_profile: ChannelProfile) -> bool:
        return bool(
            scope.is_public_channel
            or channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
            or channel_profile.interaction_mode
            in {InteractionMode.PUBLIC_COMMENT, InteractionMode.PASSIVE_CONSUME}
        )

    @staticmethod
    def _validate_target_field_value(
        raw_val: str,
        *,
        platform: str,
        norm_self: UserId | None,
        allowed_target_users: frozenset[UserId],
    ) -> str | None:
        if _CONTROL_CHARS_RE.search(raw_val) or _TARGET_INJECTION_RE.search(raw_val):
            return "target_forbidden"
        if _PATH_TRAVERSAL_RE.search(raw_val):
            return "target_forbidden"
        cleaned = raw_val.strip().lstrip("@").strip()
        if not cleaned:
            return None
        resolved_uid: UserId | None = None
        if ":" in cleaned:
            target_plat = extract_platform(cleaned, default="")
            if target_plat != platform:
                return "target_forbidden"
            parts = cleaned.split(":")
            if len(parts) != 3 or parts[1].lower() != "user" or not parts[2].strip():
                return "target_forbidden"
            resolved_uid = normalize_user_id(cleaned, default_platform=platform)
        elif cleaned.isdigit():
            resolved_uid = make_user_id(platform, cleaned)

        if resolved_uid is not None:
            if norm_self and resolved_uid == norm_self:
                return "target_forbidden"
            if allowed_target_users and resolved_uid not in allowed_target_users:
                return "target_forbidden"
        return None

    def _validate_target_boundary(
        self,
        request: ExecutionRequest,
        policy: ToolPolicySpec,
        *,
        platform: str,
        effective_self_id: UserId | None,
    ) -> tuple[str | None, frozenset[UserId]]:
        if request.target_session_id != request.scope.session_id:
            return "target_session_mismatch", frozenset()

        if not request.scope.is_private and self._allowed_groups is not None:
            if request.scope.session_id not in self._allowed_groups:
                return "target_not_allowed", frozenset()

        if request.scope.is_private:
            sid_parts = request.scope.session_id.split(":", 2)
            if (
                len(sid_parts) != 3
                or sid_parts[1].lower() not in {"dm", "private"}
                or not sid_parts[2].strip()
            ):
                return "target_session_mismatch", frozenset()
            canonical_session_user = make_user_id(platform, sid_parts[2].strip())
            norm_actor = (
                normalize_user_id(request.actor_user_id, default_platform=platform)
                if isinstance(request.actor_user_id, str) and request.actor_user_id.strip()
                else ""
            )
            if norm_actor != canonical_session_user:
                return "target_session_mismatch", frozenset()
            if (
                self._allowed_private_users is not None
                and canonical_session_user not in self._allowed_private_users
            ):
                return "target_not_allowed", frozenset()

        norm_self = (
            normalize_user_id(effective_self_id, default_platform=platform)
            if effective_self_id and str(effective_self_id).strip()
            else None
        )

        normalized_targets: list[UserId] = []
        for target_uid in request.target_user_ids:
            if not isinstance(target_uid, str) or not target_uid.strip():
                return "target_forbidden", frozenset()
            if _CONTROL_CHARS_RE.search(target_uid) or _TARGET_INJECTION_RE.search(target_uid):
                return "target_forbidden", frozenset()
            if ":" in target_uid:
                target_plat = extract_platform(target_uid, default="")
                if target_plat != platform:
                    return "target_forbidden", frozenset()
                parts = target_uid.split(":")
                if len(parts) != 3 or parts[1].lower() != "user" or not parts[2].strip():
                    return "target_forbidden", frozenset()
            norm_target = normalize_user_id(target_uid, default_platform=platform)
            if norm_self and norm_target == norm_self:
                return "target_forbidden", frozenset()
            normalized_targets.append(norm_target)

        allowed_target_users = frozenset(normalized_targets)
        for rule in policy.arg_rules:
            if not rule.is_target_field:
                continue
            if rule.name not in request.sanitized_args:
                continue
            raw_val = request.sanitized_args[rule.name]
            if raw_val is None:
                continue
            if not isinstance(raw_val, str):
                return "invalid_arguments", allowed_target_users
            field_err = self._validate_target_field_value(
                raw_val,
                platform=platform,
                norm_self=norm_self,
                allowed_target_users=allowed_target_users,
            )
            if field_err is not None:
                return field_err, allowed_target_users
        return None, allowed_target_users

    @staticmethod
    def _validate_and_sanitize_args(
        raw_args: Mapping[str, Any],
        policy: ToolPolicySpec,
    ) -> tuple[dict[str, Any] | None, str | None]:
        clean_args: dict[str, Any] = {}
        for rule in policy.arg_rules:
            if rule.name not in raw_args or raw_args[rule.name] is None:
                if rule.required:
                    return None, "invalid_arguments"
                continue

            raw_val = raw_args[rule.name]
            if rule.expected_type == "bool":
                if not isinstance(raw_val, bool):
                    return None, "invalid_arguments"
                clean_args[rule.name] = raw_val
                continue

            if rule.expected_type == "int":
                if isinstance(raw_val, bool) or not isinstance(raw_val, int):
                    return None, "invalid_arguments"
                clean_args[rule.name] = raw_val
                continue

            # expected_type == "str"
            if not isinstance(raw_val, str):
                return None, "invalid_arguments"
            stripped_ctrl = _CONTROL_CHARS_RE.sub("", raw_val)
            if _PATH_TRAVERSAL_RE.search(stripped_ctrl):
                return None, "invalid_arguments"
            cleaned = stripped_ctrl.strip()
            if rule.is_target_field and cleaned.startswith("@"):
                cleaned = cleaned.lstrip("@").strip()
            if not cleaned:
                if rule.required:
                    return None, "invalid_arguments"
                continue
            if rule.max_length > 0 and len(cleaned) > rule.max_length:
                return None, "invalid_arguments"
            if rule.allowed_values and cleaned not in rule.allowed_values:
                return None, "invalid_arguments"
            clean_args[rule.name] = cleaned

        return clean_args, None

    def _acquire_outbound_intent(
        self,
        *,
        intent_key: str,
        platform: str,
        session_id: SessionId,
    ) -> tuple[bool, str | None]:
        repo = self._outbound_intents
        if repo is None:
            return False, "outbound_intents_unavailable"
        if not intent_key:
            return False, "missing_idempotency_key"
        try:
            if hasattr(repo, "try_acquire") and callable(repo.try_acquire):
                res = repo.try_acquire(intent_key, platform, session_id)
                claimed = bool(getattr(res, "claimed", res))
            elif hasattr(repo, "claim_outbound_intent") and callable(repo.claim_outbound_intent):
                res = repo.claim_outbound_intent(
                    intent_key=intent_key,
                    platform=platform,
                    session_id=session_id,
                )
                claimed = bool(getattr(res, "claimed", res))
            else:
                return False, "outbound_intents_unavailable"
        except Exception as exc:
            logger.warning("预占 outbound_intents 失败 (%s): %s", intent_key, exc)
            return False, "outbound_intents_error"
        if not claimed:
            return False, "duplicate_intent"
        return True, None

    def _mark_outbound_sent(self, intent_key: str, *, external_ref: str = "") -> None:
        repo = self._outbound_intents
        if repo is None or not intent_key:
            return
        try:
            if hasattr(repo, "mark_sent") and callable(repo.mark_sent):
                repo.mark_sent(intent_key)
            elif hasattr(repo, "mark_outbound_sent") and callable(repo.mark_outbound_sent):
                repo.mark_outbound_sent(intent_key, external_ref=external_ref or None)
        except Exception as exc:
            logger.warning("回填 outbound_intent sent 状态失败 (%s): %s", intent_key, exc)

    def _mark_outbound_failed(self, intent_key: str, *, error_category: str) -> None:
        repo = self._outbound_intents
        if repo is None or not intent_key:
            return
        safe_category = _sanitize_error_text(error_category, max_chars=64)
        try:
            if hasattr(repo, "mark_failed") and callable(repo.mark_failed):
                repo.mark_failed(intent_key, safe_category)
            elif hasattr(repo, "mark_outbound_failed") and callable(repo.mark_outbound_failed):
                repo.mark_outbound_failed(intent_key, error_category=safe_category)
        except Exception as exc:
            logger.warning("回填 outbound_intent failed 状态失败 (%s): %s", intent_key, exc)

    def _try_reserve_quota_and_cooldown(
        self,
        *,
        session_id: SessionId,
        turn_key: str,
        tool_name: str,
        policy: ToolPolicySpec,
    ) -> tuple[str | None, tuple[bool, float | None, float]]:
        effective_cooldown = (
            policy.cooldown_seconds
            if policy.cooldown_seconds > 0.0
            else (self._cooldown_seconds if policy.has_side_effect else 0.0)
        )
        total_key = (session_id, turn_key)
        tool_key = (session_id, turn_key, tool_name)
        se_key = (session_id, tool_name)
        with self._state_lock:
            now_mono = float(self._clock())
            total_used = self._turn_total_counts.get(total_key, 0)
            tool_used = self._turn_tool_counts.get(tool_key, 0)
            if total_used >= self._max_calls_per_turn or tool_used >= policy.max_calls_per_turn:
                return "turn_quota_exceeded", (False, None, now_mono)

            if policy.has_side_effect and effective_cooldown > 0.0:
                last_ts = self._last_side_effect_ts.get(se_key)
                if last_ts is not None and (now_mono - last_ts) < effective_cooldown:
                    return "cooldown_active", (False, None, now_mono)

            if len(self._turn_total_counts) >= _MAX_TRACKED_STATE_ENTRIES:
                self._turn_total_counts.clear()
            if len(self._turn_tool_counts) >= _MAX_TRACKED_STATE_ENTRIES:
                self._turn_tool_counts.clear()
            if len(self._last_side_effect_ts) >= _MAX_TRACKED_STATE_ENTRIES:
                self._last_side_effect_ts.clear()

            had_prev_ts = se_key in self._last_side_effect_ts
            prev_ts = self._last_side_effect_ts.get(se_key)
            self._turn_total_counts[total_key] = total_used + 1
            self._turn_tool_counts[tool_key] = tool_used + 1
            if policy.has_side_effect:
                self._last_side_effect_ts[se_key] = now_mono
            return None, (had_prev_ts, prev_ts, now_mono)

    def _rollback_quota_and_cooldown(
        self,
        *,
        session_id: SessionId,
        turn_key: str,
        tool_name: str,
        has_side_effect: bool,
        reservation: tuple[bool, float | None, float],
    ) -> None:
        had_prev_ts, prev_ts, reserved_ts = reservation
        total_key = (session_id, turn_key)
        tool_key = (session_id, turn_key, tool_name)
        se_key = (session_id, tool_name)
        with self._state_lock:
            cur_total = self._turn_total_counts.get(total_key, 0)
            if cur_total <= 1:
                self._turn_total_counts.pop(total_key, None)
            else:
                self._turn_total_counts[total_key] = cur_total - 1
            cur_tool = self._turn_tool_counts.get(tool_key, 0)
            if cur_tool <= 1:
                self._turn_tool_counts.pop(tool_key, None)
            else:
                self._turn_tool_counts[tool_key] = cur_tool - 1
            if has_side_effect and self._last_side_effect_ts.get(se_key) == reserved_ts:
                if had_prev_ts and prev_ts is not None:
                    self._last_side_effect_ts[se_key] = prev_ts
                else:
                    self._last_side_effect_ts.pop(se_key, None)

    async def execute(
        self,
        request: ExecutionRequest,
        *,
        executor: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | Any,
        ctx: Any = None,
        fallback_text: str = "",
        turn_id: str = "",
        self_id: UserId | None = None,
        is_muted: bool | None = None,
    ) -> ExecutionResult[dict[str, Any]]:
        """执行 8 步能力与副作用检查链，任一环节不通过一律 fail-closed。"""
        if not isinstance(request, ExecutionRequest):
            return ExecutionResult.failed("invalid_request")

        # 策略表损坏/缺失一律 fail-closed
        if not _validate_policy_table(self._policies):
            return ExecutionResult.failed("policy_invalid")

        # Step 1: 会话范围校验（静音 / 公域无条件拒绝副作用及未显式允许公域的工具）
        if self._is_session_muted(request.scope.session_id, ctx, is_muted):
            return ExecutionResult.failed("session_muted")

        policy: ToolPolicySpec | None = self._policies.get(request.tool_name)
        is_public = self._is_public_channel(request.scope, request.channel_profile)
        if is_public and (
            policy is None or policy.has_side_effect or not policy.allow_public_channel
        ):
            return ExecutionResult.failed("public_channel_forbidden")

        # Step 3a (需先确认策略存在以便 Step 2 核验平台): 未知工具拒绝
        if policy is None:
            return ExecutionResult.failed("unknown_tool")

        # Step 2: 平台范围校验
        platform = (request.scope.platform or "").strip().lower()
        session_platform = extract_platform(request.scope.session_id, default="")
        if (
            not platform
            or (session_platform and session_platform != platform)
            or platform not in policy.allowed_platforms
        ):
            return ExecutionResult.failed("platform_not_allowed")

        # Step 3b: 工具能力枚举与副作用权威比对（防伪造绕过）
        if (
            not isinstance(request.capability, ToolCapability)
            or request.capability != policy.capability
            or not isinstance(request.has_side_effect, bool)
            or request.has_side_effect != policy.has_side_effect
        ):
            return ExecutionResult.failed("policy_mismatch")

        # Step 4: 目标白名单与防越权校验（私聊同步核对 actor 与 session 归属）
        effective_self_id = self_id if self_id is not None else getattr(ctx, "self_id", None)
        target_err, allowed_target_users = self._validate_target_boundary(
            request,
            policy,
            platform=platform,
            effective_self_id=effective_self_id,
        )
        if target_err is not None:
            return ExecutionResult.failed(target_err)

        # Step 6: 参数强 Schema 校验与清洗（并对清洗后目标字段二次复检，消除清洗前后漂移）
        clean_args, arg_err = self._validate_and_sanitize_args(request.sanitized_args, policy)
        if arg_err is not None or clean_args is None:
            return ExecutionResult.failed(arg_err or "invalid_arguments")

        norm_self = (
            normalize_user_id(effective_self_id, default_platform=platform)
            if effective_self_id and str(effective_self_id).strip()
            else None
        )
        for rule in policy.arg_rules:
            if not rule.is_target_field or rule.name not in clean_args:
                continue
            clean_target_val = clean_args[rule.name]
            if not isinstance(clean_target_val, str):
                return ExecutionResult.failed("invalid_arguments")
            recheck_err = self._validate_target_field_value(
                clean_target_val,
                platform=platform,
                norm_self=norm_self,
                allowed_target_users=allowed_target_users,
            )
            if recheck_err is not None:
                return ExecutionResult.failed(recheck_err)

        # Step 5: 并发原子额度与副作用冷却检查 + 预占（在 await 前持锁落账，杜绝并发竞态穿透）
        effective_turn_id = str(turn_id or "").strip() or request.request_id
        quota_err, reservation = self._try_reserve_quota_and_cooldown(
            session_id=request.scope.session_id,
            turn_key=effective_turn_id,
            tool_name=request.tool_name,
            policy=policy,
        )
        if quota_err is not None:
            return ExecutionResult.failed(quota_err)

        # Step 7: 权威副作用预占 outbound_intents（只读工具绝不占用；预占失败则回滚额度/冷却）
        authoritative_side_effect = policy.has_side_effect
        intent_key = request.idempotency_key
        if authoritative_side_effect:
            acquired, intent_err = self._acquire_outbound_intent(
                intent_key=intent_key,
                platform=platform,
                session_id=request.scope.session_id,
            )
            if not acquired:
                self._rollback_quota_and_cooldown(
                    session_id=request.scope.session_id,
                    turn_key=effective_turn_id,
                    tool_name=request.tool_name,
                    has_side_effect=authoritative_side_effect,
                    reservation=reservation,
                )
                return ExecutionResult.failed(intent_err or "outbound_intents_unavailable")

        # Step 8: 受控执行与脱敏结果（仅传入清洗后的 clean_args，失败零脏写）

        try:
            if hasattr(executor, "execute_ai_tool") and callable(executor.execute_ai_tool):
                raw_result = await executor.execute_ai_tool(
                    request.tool_name,
                    dict(clean_args),
                    ctx,
                    fallback_text=fallback_text,
                )
            elif callable(executor):
                raw_result = await executor(request.tool_name, dict(clean_args))
            else:
                raise TypeError("executor 不可调用")
        except Exception as exc:
            safe_err = _sanitize_error_text(f"{type(exc).__name__}: {exc}")
            if authoritative_side_effect:
                self._mark_outbound_failed(intent_key, error_category=safe_err)
            logger.warning(
                "[%s] 受控执行工具 %s 异常，已脱敏降级: %s",
                request.scope.session_id,
                request.tool_name,
                safe_err,
            )
            return ExecutionResult.failed(f"execution_error:{safe_err}")

        if not isinstance(raw_result, Mapping):
            if authoritative_side_effect:
                self._mark_outbound_failed(intent_key, error_category="invalid_tool_result")
            return ExecutionResult.failed("invalid_tool_result")

        result_dict = dict(raw_result)
        if not bool(result_dict.get("ok")):
            err_msg = _sanitize_error_text(result_dict.get("error") or "tool_returned_not_ok")
            if authoritative_side_effect:
                self._mark_outbound_failed(intent_key, error_category=err_msg)
            return ExecutionResult.failed(err_msg)

        if authoritative_side_effect:
            ext_ref = str(result_dict.get("message_id") or result_dict.get("sticker") or "").strip()
            self._mark_outbound_sent(intent_key, external_ref=ext_ref)
        return ExecutionResult.completed(result_dict)


__all__ = [
    "DEFAULT_TOOL_POLICIES",
    "ArgRule",
    "ExecutionGuard",
    "ExecutionRequest",
    "ToolCapability",
    "ToolPolicySpec",
]
