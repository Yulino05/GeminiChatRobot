"""独立本地 Token 预算领域模型与确定性降级门禁。

职责与边界：
- 仅依赖标准库与 `core.*`（配置快照与 `TokenBudgetRepository`），不导入 `integrations/*`、
  `adapters/*`、`tools/*` 或任何第三方供应商 SDK；
- 独立于 `TokenLedger`，不承担计费、账单或供应商对账职责；`ENABLE_TOKEN_LEDGER=false` 时
  预算预留、结算、跨本地零点重置与重启恢复仍完整生效；
- 预算单位严格为 `input_tokens + output_tokens`，`cached_tokens` 仅作使用量元数据不重复计入；
- 供应商未返回有效 usage 时，成功调用按预留上限结算并记录 `usage_missing`，失败调用释放预留；
- 仓储缺失、SQLite 异常、claim 状态冲突或预算配置非法（如日上限 < 主人保留额）时一律
  fail-closed 返回 `budget_unavailable`，拒绝全部模型调用。
"""

from __future__ import annotations

import logging
import re
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from core.config_values import (
    TOKEN_BUDGET_DAILY_LIMIT_MAX,
    TOKEN_BUDGET_DAILY_LIMIT_MIN,
    TOKEN_BUDGET_INPUT_RESERVE_MIN,
    TOKEN_BUDGET_MAX_CALL_RESERVATION_MAX,
    TOKEN_BUDGET_MAX_CALL_RESERVATION_MIN,
    TOKEN_BUDGET_OWNER_RESERVE_MIN,
    TokenBudgetConfig,
)
from core.memory.token_budget_store import (
    MAX_CLAIM_ID_CHARS,
    MAX_TASK_TYPE_CHARS,
    DailyTokenUsage,
    TokenBudgetClaim,
    TokenBudgetRepository,
)
from core.memory.token_budget_store import TokenBudgetPriority as BudgetPriority

logger = logging.getLogger(__name__)

# 与仓储层保持同一优先级枚举，顺序固定为后台 < 群聊 < 主人私聊。
PRIORITY_ORDER: tuple[BudgetPriority, ...] = (
    BudgetPriority.BACKGROUND,
    BudgetPriority.GROUP,
    BudgetPriority.OWNER_DM,
)

_QUOTA_BLOCK_REASONS: frozenset[str] = frozenset(
    {
        "budget_blocked_background",
        "budget_blocked_group",
        "budget_exhausted",
    }
)
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_IDENT_RE = re.compile(r"\A[A-Za-z0-9_.-]+\Z")


def _default_local_clock() -> datetime:
    """返回携带本机时区的当前时间，用于按本地日历日分桶。"""
    return datetime.now().astimezone()


def _validate_non_negative_int(field_name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} 必须为整数")
    if value < 0:
        raise ValueError(f"{field_name} 不能为负数: {value}")
    return value


def _normalize_priority(priority: BudgetPriority | str) -> BudgetPriority:
    if isinstance(priority, BudgetPriority):
        return priority
    if not isinstance(priority, str):
        raise TypeError("priority 必须为 BudgetPriority 或字符串")
    try:
        return BudgetPriority(priority)
    except ValueError as exc:
        raise ValueError(f"非法的预算优先级: {priority!r}") from exc


def _sanitize_task_type(task_type: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", str(task_type or "").strip()).strip("._-")
    if not cleaned:
        return "call"
    return cleaned[:MAX_TASK_TYPE_CHARS]


@dataclass(frozen=True)
class BudgetRequest:
    """单次模型调用的脱敏预算预检请求（仅含标量字段，不含正文或凭证）。"""

    claim_id: str
    task_type: str
    priority: BudgetPriority
    is_owner_dm: bool
    reserved_tokens: int

    def __post_init__(self) -> None:
        if not isinstance(self.claim_id, str) or not self.claim_id:
            raise ValueError("claim_id 必须为非空字符串")
        if len(self.claim_id) > MAX_CLAIM_ID_CHARS or not _IDENT_RE.fullmatch(self.claim_id):
            raise ValueError(f"claim_id 必须为 1..{MAX_CLAIM_ID_CHARS} 字符且仅含 [A-Za-z0-9_.-]")
        if not isinstance(self.task_type, str) or not self.task_type:
            raise ValueError("task_type 必须为非空字符串")
        if len(self.task_type) > MAX_TASK_TYPE_CHARS or not _IDENT_RE.fullmatch(self.task_type):
            raise ValueError(f"task_type 必须为 1..{MAX_TASK_TYPE_CHARS} 字符且仅含 [A-Za-z0-9_.-]")
        object.__setattr__(self, "priority", _normalize_priority(self.priority))
        if not isinstance(self.is_owner_dm, bool):
            raise TypeError("is_owner_dm 必须为布尔值")
        object.__setattr__(
            self,
            "reserved_tokens",
            _validate_non_negative_int("reserved_tokens", self.reserved_tokens),
        )


@dataclass(frozen=True)
class BudgetDecision:
    """预算预检结果（脱敏标量，可安全写入日志或向上传递）。"""

    allowed: bool
    reason: str
    claim_id: str
    local_date: str
    remaining_tokens: int
    reserved_tokens: int = 0
    idempotent: bool = False


@dataclass(frozen=True)
class BudgetUsage:
    """供应商无关的单次调用使用量 DTO。

    预算消耗严格定义为 `input_tokens + output_tokens`，`cached_tokens` 仅作元数据不重复相加。
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    usage_missing: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "input_tokens",
            _validate_non_negative_int("input_tokens", self.input_tokens),
        )
        object.__setattr__(
            self,
            "output_tokens",
            _validate_non_negative_int("output_tokens", self.output_tokens),
        )
        object.__setattr__(
            self,
            "cached_tokens",
            _validate_non_negative_int("cached_tokens", self.cached_tokens),
        )
        object.__setattr__(self, "usage_missing", bool(self.usage_missing))

    @property
    def billable_tokens(self) -> int:
        """本次调用应计入日预算的 Token 数（`input_tokens + output_tokens`，不重复叠加缓存）。"""
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class BudgetSettlement:
    """预算结算结果快照。"""

    claim_id: str
    local_date: str
    settled_tokens: int
    reserved_tokens: int
    usage: BudgetUsage
    usage_missing: bool
    status: str = "settled"


class TokenBudgetExceeded(RuntimeError):  # noqa: N818
    """可判定的预算降级/不可用异常（严禁送入 `LLMErrorReporter` 重复告警）。"""

    def __init__(self, decision: BudgetDecision) -> None:
        self.decision = decision
        self.reason = decision.reason
        super().__init__(f"token_budget_exceeded:{decision.reason}")

    @property
    def is_unavailable(self) -> bool:
        """是否为仓储或配置不可用触发的 fail-closed 拒绝。"""
        return self.reason == "budget_unavailable"


class TokenBudget:
    """本地 Token 预算门禁（按本地日历日独立计数，支持热重载配置与可注入时钟）。"""

    def __init__(
        self,
        repo: TokenBudgetRepository | None,
        config: Any,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._repo = repo
        self._config = config
        self._clock: Callable[[], datetime] = clock or _default_local_clock
        self._usage_missing_count: int = 0

    @property
    def usage_missing_count(self) -> int:
        """累计遇到供应商缺失 usage 并按预留上限结算的次数。"""
        return self._usage_missing_count

    def _now_local(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            return now.astimezone()
        return now

    def current_local_date(self) -> str:
        """返回本机当前本地日历日 `YYYY-MM-DD`。"""
        return self._now_local().date().isoformat()

    def _current_wall_ts(self) -> int:
        return max(0, int(self._now_local().timestamp()))

    def _read_valid_config(self) -> TokenBudgetConfig | None:
        cfg = self._config
        if cfg is None:
            return None

        if isinstance(cfg, TokenBudgetConfig):
            snapshot = cfg
        else:
            try:
                snapshot = TokenBudgetConfig(
                    daily_limit=cfg.token_budget_daily_limit,
                    owner_reserve=cfg.token_budget_owner_reserve,
                    input_reserve=cfg.token_budget_input_reserve,
                    max_call_reservation=cfg.token_budget_max_call_reservation,
                    config_valid=bool(getattr(cfg, "token_budget_config_valid", True)),
                )
            except AttributeError:
                return None

        if not snapshot.config_valid:
            return None
        for val in (
            snapshot.daily_limit,
            snapshot.owner_reserve,
            snapshot.input_reserve,
            snapshot.max_call_reservation,
        ):
            if isinstance(val, bool) or not isinstance(val, int):
                return None
        if not (
            TOKEN_BUDGET_DAILY_LIMIT_MIN <= snapshot.daily_limit <= TOKEN_BUDGET_DAILY_LIMIT_MAX
        ):
            return None
        if not (TOKEN_BUDGET_OWNER_RESERVE_MIN <= snapshot.owner_reserve <= snapshot.daily_limit):
            return None
        if not (
            TOKEN_BUDGET_MAX_CALL_RESERVATION_MIN
            <= snapshot.max_call_reservation
            <= TOKEN_BUDGET_MAX_CALL_RESERVATION_MAX
        ):
            return None
        if not (
            TOKEN_BUDGET_INPUT_RESERVE_MIN
            <= snapshot.input_reserve
            <= snapshot.max_call_reservation
        ):
            return None
        return snapshot

    def estimate_reservation(self, *, max_output_tokens: int | None) -> int:
        """按固定输入预留上限与 `max_output_tokens` 计算单次预留量（无分词器估算）。"""
        snapshot = self._read_valid_config()
        if snapshot is None:
            return 0
        output_part = 0
        if max_output_tokens is not None and not isinstance(max_output_tokens, bool):
            try:
                output_part = max(0, int(max_output_tokens))
            except (TypeError, ValueError):
                output_part = 0
        return min(snapshot.max_call_reservation, snapshot.input_reserve + output_part)

    def build_request(
        self,
        *,
        task_type: str,
        priority: BudgetPriority | str,
        max_output_tokens: int | None = None,
        reserved_tokens: int | None = None,
        claim_id: str | None = None,
        is_owner_dm: bool | None = None,
    ) -> BudgetRequest:
        """构造单次模型调用的脱敏 `BudgetRequest`。"""
        norm_priority = _normalize_priority(priority)
        safe_task = _sanitize_task_type(task_type)
        effective_claim_id = claim_id or f"llm.{safe_task}.{uuid.uuid4().hex}"
        effective_reserved = (
            self.estimate_reservation(max_output_tokens=max_output_tokens)
            if reserved_tokens is None
            else _validate_non_negative_int("reserved_tokens", reserved_tokens)
        )
        owner_dm = (
            (norm_priority is BudgetPriority.OWNER_DM) if is_owner_dm is None else bool(is_owner_dm)
        )
        return BudgetRequest(
            claim_id=effective_claim_id,
            task_type=safe_task,
            priority=norm_priority,
            is_owner_dm=owner_dm,
            reserved_tokens=effective_reserved,
        )

    def reserve(self, request: BudgetRequest) -> BudgetDecision:
        """执行确定性预算预留；仓储或配置异常时一律 fail-closed 返回 `budget_unavailable`。"""
        local_date = self.current_local_date()
        now_ts = self._current_wall_ts()

        snapshot = self._read_valid_config()
        if self._repo is None or snapshot is None:
            logger.warning(
                "Token 预算门禁 fail-closed（budget_unavailable）：repo_ready=%s config_valid=%s",
                self._repo is not None,
                snapshot is not None,
            )
            return BudgetDecision(
                allowed=False,
                reason="budget_unavailable",
                claim_id=request.claim_id,
                local_date=local_date,
                remaining_tokens=0,
            )

        try:
            result = self._repo.reserve(
                claim_id=request.claim_id,
                local_date=local_date,
                priority=request.priority,
                task_type=request.task_type,
                reserved_tokens=request.reserved_tokens,
                daily_limit=snapshot.daily_limit,
                owner_reserve=snapshot.owner_reserve,
                now_ts=now_ts,
            )
        except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.warning(
                "Token 预算预留异常，已 fail-closed 拒绝调用 (claim=%s, err=%s)",
                request.claim_id,
                type(exc).__name__,
            )
            return BudgetDecision(
                allowed=False,
                reason="budget_unavailable",
                claim_id=request.claim_id,
                local_date=local_date,
                remaining_tokens=0,
            )

        if result.allowed:
            reserved_amount = (
                result.claim.reserved_tokens
                if result.claim is not None
                else request.reserved_tokens
            )
            return BudgetDecision(
                allowed=True,
                reason=result.reason,
                claim_id=request.claim_id,
                local_date=result.daily_usage.local_date,
                remaining_tokens=result.remaining_tokens,
                reserved_tokens=reserved_amount,
                idempotent=result.idempotent,
            )

        if result.reason in _QUOTA_BLOCK_REASONS:
            return BudgetDecision(
                allowed=False,
                reason=result.reason,
                claim_id=request.claim_id,
                local_date=result.daily_usage.local_date,
                remaining_tokens=result.remaining_tokens,
                reserved_tokens=0,
                idempotent=result.idempotent,
            )

        logger.warning(
            "Token 预算 claim 状态异常（reason=%s, claim=%s），已按 budget_unavailable 拒绝",
            result.reason,
            request.claim_id,
        )
        return BudgetDecision(
            allowed=False,
            reason="budget_unavailable",
            claim_id=request.claim_id,
            local_date=result.daily_usage.local_date,
            remaining_tokens=0,
            reserved_tokens=0,
            idempotent=result.idempotent,
        )

    def settle(
        self,
        claim_id: str,
        usage: BudgetUsage | None,
        *,
        reserved_tokens: int | None = None,
    ) -> BudgetSettlement:
        """按供应商无关 `BudgetUsage` 结算已预留 claim。

        - 若 `usage` 为 `None` 或 `usage.usage_missing=True`，按该 claim 的预留上限结算并记录
          `usage_missing`，绝不将缺失 usage 伪装为零消耗；
        - 若仓储不可用或结算持久化失败，抛出 `TokenBudgetExceeded(reason="budget_unavailable")`。
        """
        local_date = self.current_local_date()
        now_ts = self._current_wall_ts()

        if self._repo is None:
            raise TokenBudgetExceeded(
                BudgetDecision(
                    allowed=False,
                    reason="budget_unavailable",
                    claim_id=claim_id,
                    local_date=local_date,
                    remaining_tokens=0,
                )
            )

        effective_usage = usage if usage is not None else BudgetUsage(usage_missing=True)
        is_missing = effective_usage.usage_missing

        try:
            existing_claim: TokenBudgetClaim | None = None
            if is_missing:
                existing_claim = self._repo.get_claim(claim_id)
                if existing_claim is None:
                    raise LookupError("claim_not_found")
                actual_tokens = existing_claim.reserved_tokens
            else:
                actual_tokens = effective_usage.billable_tokens

            settled_claim = self._repo.settle(claim_id, actual_tokens, now_ts=now_ts)
        except (sqlite3.Error, OSError, RuntimeError, LookupError, ValueError, TypeError) as exc:
            logger.warning(
                "Token 预算结算失败（claim=%s, err=%s），标记 budget_unavailable",
                claim_id,
                type(exc).__name__,
            )
            raise TokenBudgetExceeded(
                BudgetDecision(
                    allowed=False,
                    reason="budget_unavailable",
                    claim_id=claim_id,
                    local_date=local_date,
                    remaining_tokens=0,
                )
            ) from exc

        if is_missing:
            self._usage_missing_count += 1
            logger.warning(
                "Provider 响应缺失 usage（usage_missing），claim=%s 已按预留上限 %d 结算",
                settled_claim.claim_id,
                settled_claim.actual_tokens,
            )

        return BudgetSettlement(
            claim_id=settled_claim.claim_id,
            local_date=settled_claim.local_date,
            settled_tokens=settled_claim.actual_tokens,
            reserved_tokens=(
                settled_claim.reserved_tokens
                if reserved_tokens is None
                else max(0, int(reserved_tokens))
            ),
            usage=effective_usage,
            usage_missing=is_missing,
            status=settled_claim.status.value,
        )

    def release(self, claim_id: str) -> bool:
        """调用失败时释放已预留的 claim；异常时只记脱敏 WARNING，不掩盖原始 Provider 错误。"""
        if self._repo is None:
            return False
        now_ts = self._current_wall_ts()
        try:
            self._repo.release(claim_id, now_ts=now_ts)
            return True
        except (sqlite3.Error, OSError, RuntimeError, LookupError, ValueError, TypeError) as exc:
            logger.warning(
                "Token 预算预留释放失败（claim=%s, err=%s）",
                claim_id,
                type(exc).__name__,
            )
            return False

    def recover_stale_claims(self, *, older_than_ts: int | None = None) -> int:
        """启动恢复遗留 `reserved` claim 为 `aborted` 并归还预留额。"""
        if self._repo is None:
            return 0
        now_ts = self._current_wall_ts()
        try:
            recovered = self._repo.recover_stale_claims(
                older_than_ts=older_than_ts,
                now_ts=now_ts,
            )
            if recovered > 0:
                logger.info("Token 预算启动恢复：已将 %d 条遗留 reserved claim 归还", recovered)
            return recovered
        except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.warning(
                "Token 预算启动恢复失败（err=%s）",
                type(exc).__name__,
            )
            return 0

    def get_daily_usage(self, local_date: str | None = None) -> DailyTokenUsage | None:
        """只读查询指定（默认当前）本地日历日的预算汇总。"""
        if self._repo is None:
            return None
        target_date = local_date or self.current_local_date()
        try:
            return self._repo.get_daily_usage(target_date)
        except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError):
            return None

    def can_afford(
        self,
        *,
        priority: BudgetPriority | str,
        max_output_tokens: int | None = None,
        reserved_tokens: int | None = None,
    ) -> BudgetDecision:
        """只读预检当前本地日历日是否有足够预算发起指定优先级的调用（不写入 claim）。"""
        local_date = self.current_local_date()
        norm_priority = _normalize_priority(priority)
        snapshot = self._read_valid_config()
        if self._repo is None or snapshot is None:
            return BudgetDecision(
                allowed=False,
                reason="budget_unavailable",
                claim_id="",
                local_date=local_date,
                remaining_tokens=0,
            )
        effective_reserved = (
            self.estimate_reservation(max_output_tokens=max_output_tokens)
            if reserved_tokens is None
            else _validate_non_negative_int("reserved_tokens", reserved_tokens)
        )
        try:
            daily = self._repo.get_daily_usage_or_default(local_date)
        except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError):
            return BudgetDecision(
                allowed=False,
                reason="budget_unavailable",
                claim_id="",
                local_date=local_date,
                remaining_tokens=0,
            )
        ceiling = (
            snapshot.daily_limit
            if norm_priority is BudgetPriority.OWNER_DM
            else max(0, snapshot.daily_limit - snapshot.owner_reserve)
        )
        committed = daily.committed_tokens
        remaining = max(0, ceiling - committed)
        if committed + effective_reserved > ceiling:
            if norm_priority is BudgetPriority.BACKGROUND:
                reason = "budget_blocked_background"
            elif norm_priority is BudgetPriority.GROUP:
                reason = "budget_blocked_group"
            else:
                reason = "budget_exhausted"
            return BudgetDecision(
                allowed=False,
                reason=reason,
                claim_id="",
                local_date=local_date,
                remaining_tokens=remaining,
                reserved_tokens=0,
            )
        return BudgetDecision(
            allowed=True,
            reason="ok",
            claim_id="",
            local_date=local_date,
            remaining_tokens=remaining,
            reserved_tokens=effective_reserved,
        )


__all__ = [
    "PRIORITY_ORDER",
    "BudgetDecision",
    "BudgetPriority",
    "BudgetRequest",
    "BudgetSettlement",
    "BudgetUsage",
    "TokenBudget",
    "TokenBudgetExceeded",
]
