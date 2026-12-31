"""独立本地 Token 预算 SQLite 仓储（schema v9）。

职责与边界：
- 管理 `token_budget_daily`（按本地日历日 `YYYY-MM-DD` 惰性建行的已用/预留计数）与
  `token_budget_claims`（幂等预留、实际用量结算、异常释放、启动恢复遗留 `reserved -> aborted`）；
- 全部写操作在 `self._lock` 与独立 `BEGIN IMMEDIATE` 事务内原子执行，确保并发预留与跨日切换一致性；
- 严格校验 `local_date`、`claim_id`、`task_type`、`priority` 与非负整数，拒收空值、换行、控制字符、
  敏感凭证键值及任意正文片段；
- 不依赖 `TokenLedger`，不混入供应商 SDK 原对象，不承担计费或费用计算；
- 对外入口：`MAX_CLAIM_ID_CHARS`、`MAX_TASK_TYPE_CHARS`、`TokenBudgetPriority`、
  `TokenBudgetClaimStatus`、`DailyTokenUsage`、`TokenBudgetClaim`、
  `TokenBudgetReserveResult`、`TokenBudgetRepository`。
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum

from core.memory.database import BaseRepository

MAX_CLAIM_ID_CHARS: int = 160
MAX_TASK_TYPE_CHARS: int = 64

_LOCAL_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
_CLAIM_ID_RE = re.compile(rf"\A[A-Za-z0-9_.-]{{1,{MAX_CLAIM_ID_CHARS}}}\Z")
_TASK_TYPE_RE = re.compile(rf"\A[A-Za-z0-9_.-]{{1,{MAX_TASK_TYPE_CHARS}}}\Z")
_IDENT_SPLIT_RE = re.compile(r"[_.-]+")

_FORBIDDEN_IDENT_SEGMENTS: frozenset[str] = frozenset(
    {
        "cookie",
        "cookies",
        "sessdata",
        "password",
        "passwd",
        "secret",
        "authorization",
        "bearer",
        "dedeuserid",
        "apikey",
        "bili_jct",
    }
)
_FORBIDDEN_IDENT_SUBSTRINGS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "sessdata",
    "bili_jct",
    "refresh_token",
    "access_token",
    "private_key",
    "wbi_key",
    "set_cookie",
    "cookie",
    "password",
    "secret",
)


class TokenBudgetPriority(StrEnum):
    """Token 预算确定性降级优先级（顺序固定为后台、群聊、主人私聊）。"""

    BACKGROUND = "background"
    GROUP = "group"
    OWNER_DM = "owner_dm"


class TokenBudgetClaimStatus(StrEnum):
    """Token 预算预留单生命周期状态枚举。"""

    RESERVED = "reserved"
    SETTLED = "settled"
    RELEASED = "released"
    ABORTED = "aborted"


def _normalize_non_negative_int(field_name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} 必须为整数")
    if value < 0:
        raise ValueError(f"{field_name} 不能为负数: {value}")
    return value


def _normalize_local_date(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("local_date 必须为字符串")
    if not _LOCAL_DATE_RE.fullmatch(value):
        raise ValueError(f"local_date 必须为严格 YYYY-MM-DD 格式: {value!r}")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"非法的本地日历日期: {value!r}") from exc
    return value


def _reject_sensitive_identifier(field_name: str, value: str) -> None:
    lowered = value.lower()
    normalized = lowered.replace("-", "_").replace(".", "_")
    for sub in _FORBIDDEN_IDENT_SUBSTRINGS:
        if sub in normalized:
            raise ValueError(f"{field_name} 严禁包含敏感凭证关键词")
    segments = [seg for seg in _IDENT_SPLIT_RE.split(lowered) if seg]
    for seg in segments:
        if seg in _FORBIDDEN_IDENT_SEGMENTS:
            raise ValueError(f"{field_name} 严禁包含敏感凭证关键词")


def _normalize_claim_id(claim_id: str) -> str:
    if not isinstance(claim_id, str):
        raise TypeError("claim_id 必须为字符串")
    if not _CLAIM_ID_RE.fullmatch(claim_id):
        raise ValueError(
            f"claim_id 必须为 1..{MAX_CLAIM_ID_CHARS} 字符且仅含 [A-Za-z0-9_.-]，严禁空值、空白或控制字符"
        )
    _reject_sensitive_identifier("claim_id", claim_id)
    return claim_id


def _normalize_task_type(task_type: str) -> str:
    if not isinstance(task_type, str):
        raise TypeError("task_type 必须为字符串")
    if not _TASK_TYPE_RE.fullmatch(task_type):
        raise ValueError(
            f"task_type 必须为 1..{MAX_TASK_TYPE_CHARS} 字符且仅含 [A-Za-z0-9_.-]，严禁空值、空白或控制字符"
        )
    _reject_sensitive_identifier("task_type", task_type)
    return task_type


def _normalize_priority(priority: TokenBudgetPriority | str) -> TokenBudgetPriority:
    if isinstance(priority, TokenBudgetPriority):
        return priority
    if not isinstance(priority, str):
        raise TypeError("priority 必须为 TokenBudgetPriority 或字符串")
    try:
        return TokenBudgetPriority(priority)
    except ValueError as exc:
        raise ValueError(f"非法的预算优先级: {priority!r}") from exc


def _normalize_status(status: TokenBudgetClaimStatus | str) -> TokenBudgetClaimStatus:
    if isinstance(status, TokenBudgetClaimStatus):
        return status
    if not isinstance(status, str):
        raise TypeError("status 必须为 TokenBudgetClaimStatus 或字符串")
    try:
        return TokenBudgetClaimStatus(status)
    except ValueError as exc:
        raise ValueError(f"非法的预算 claim 状态: {status!r}") from exc


def _blocked_reason_for_priority(priority: TokenBudgetPriority) -> str:
    if priority is TokenBudgetPriority.BACKGROUND:
        return "budget_blocked_background"
    if priority is TokenBudgetPriority.GROUP:
        return "budget_blocked_group"
    return "budget_exhausted"


def _ceiling_for_priority(
    priority: TokenBudgetPriority,
    *,
    daily_limit: int,
    owner_reserve: int,
) -> int:
    if priority is TokenBudgetPriority.OWNER_DM:
        return daily_limit
    return max(0, daily_limit - owner_reserve)


@dataclass(frozen=True)
class DailyTokenUsage:
    """单个本地日历日的 Token 预算聚合计数快照。"""

    local_date: str
    used_tokens: int = 0
    reserved_tokens: int = 0
    updated_at: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "local_date", _normalize_local_date(self.local_date))
        object.__setattr__(
            self,
            "used_tokens",
            _normalize_non_negative_int("used_tokens", self.used_tokens),
        )
        object.__setattr__(
            self,
            "reserved_tokens",
            _normalize_non_negative_int("reserved_tokens", self.reserved_tokens),
        )
        object.__setattr__(
            self,
            "updated_at",
            _normalize_non_negative_int("updated_at", self.updated_at),
        )

    @property
    def committed_tokens(self) -> int:
        """当前已用与未结算预留 Token 总量。"""
        return self.used_tokens + self.reserved_tokens


@dataclass(frozen=True)
class TokenBudgetClaim:
    """单次模型调用的持久化预算预留单快照。"""

    claim_id: str
    local_date: str
    priority: TokenBudgetPriority
    task_type: str
    reserved_tokens: int
    actual_tokens: int = 0
    status: TokenBudgetClaimStatus = TokenBudgetClaimStatus.RESERVED
    created_at: int = 0
    settled_at: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "claim_id", _normalize_claim_id(self.claim_id))
        object.__setattr__(self, "local_date", _normalize_local_date(self.local_date))
        object.__setattr__(self, "priority", _normalize_priority(self.priority))
        object.__setattr__(self, "task_type", _normalize_task_type(self.task_type))
        object.__setattr__(
            self,
            "reserved_tokens",
            _normalize_non_negative_int("reserved_tokens", self.reserved_tokens),
        )
        object.__setattr__(
            self,
            "actual_tokens",
            _normalize_non_negative_int("actual_tokens", self.actual_tokens),
        )
        object.__setattr__(self, "status", _normalize_status(self.status))
        object.__setattr__(
            self,
            "created_at",
            _normalize_non_negative_int("created_at", self.created_at),
        )
        object.__setattr__(
            self,
            "settled_at",
            _normalize_non_negative_int("settled_at", self.settled_at),
        )


@dataclass(frozen=True)
class TokenBudgetReserveResult:
    """预算预留原子执行结果（含脱敏原因码、剩余额度及幂等重放标记）。"""

    allowed: bool
    reason: str
    claim: TokenBudgetClaim | None
    daily_usage: DailyTokenUsage
    remaining_tokens: int
    idempotent: bool = False


class TokenBudgetRepository(BaseRepository):
    """负责 `token_budget_daily` 与 `token_budget_claims` 的原子持久化操作。"""

    @staticmethod
    def _resolve_wall_ts(now_ts: int | None) -> int:
        if now_ts is None:
            return int(time.time())
        return _normalize_non_negative_int("now_ts", now_ts)

    @staticmethod
    def _row_to_daily(row: sqlite3.Row) -> DailyTokenUsage:
        return DailyTokenUsage(
            local_date=str(row["local_date"]),
            used_tokens=int(row["used_tokens"]),
            reserved_tokens=int(row["reserved_tokens"]),
            updated_at=int(row["updated_at"]),
        )

    @staticmethod
    def _row_to_claim(row: sqlite3.Row) -> TokenBudgetClaim:
        return TokenBudgetClaim(
            claim_id=str(row["claim_id"]),
            local_date=str(row["local_date"]),
            priority=TokenBudgetPriority(str(row["priority"])),
            task_type=str(row["task_type"]),
            reserved_tokens=int(row["reserved_tokens"]),
            actual_tokens=int(row["actual_tokens"]),
            status=TokenBudgetClaimStatus(str(row["status"])),
            created_at=int(row["created_at"]),
            settled_at=int(row["settled_at"]),
        )

    def _read_daily_in_tx(self, local_date: str) -> DailyTokenUsage:
        row = self._conn.execute(
            "SELECT * FROM token_budget_daily WHERE local_date = ?",
            (local_date,),
        ).fetchone()
        if row is None:
            return DailyTokenUsage(local_date=local_date)
        return self._row_to_daily(row)

    def get_daily_usage(self, local_date: str) -> DailyTokenUsage | None:
        """读取指定本地日历日的预算汇总；该日尚未产生预留记录时返回 `None`。"""
        norm_date = _normalize_local_date(local_date)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM token_budget_daily WHERE local_date = ?",
                (norm_date,),
            ).fetchone()
        return self._row_to_daily(row) if row is not None else None

    def get_daily_usage_or_default(self, local_date: str) -> DailyTokenUsage:
        """读取指定本地日历日的预算汇总；不存在时返回零值快照（不提前写入空行）。"""
        norm_date = _normalize_local_date(local_date)
        existing = self.get_daily_usage(norm_date)
        return existing if existing is not None else DailyTokenUsage(local_date=norm_date)

    def get_claim(self, claim_id: str) -> TokenBudgetClaim | None:
        """按 `claim_id` 查询预算预留单；不存在时返回 `None`。"""
        norm_id = _normalize_claim_id(claim_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM token_budget_claims WHERE claim_id = ?",
                (norm_id,),
            ).fetchone()
        return self._row_to_claim(row) if row is not None else None

    def list_claims(
        self,
        *,
        local_date: str | None = None,
        status: TokenBudgetClaimStatus | str | None = None,
        limit: int = 100,
    ) -> list[TokenBudgetClaim]:
        """按可选 `local_date` 与 `status` 查询预算预留单（按创建时间倒序）。"""
        clauses: list[str] = []
        params: list[object] = []
        if local_date is not None:
            clauses.append("local_date = ?")
            params.append(_normalize_local_date(local_date))
        if status is not None:
            clauses.append("status = ?")
            params.append(_normalize_status(status).value)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, _normalize_non_negative_int("limit", limit)))

        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM token_budget_claims
                {where_sql}
                ORDER BY created_at DESC, claim_id ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._row_to_claim(r) for r in rows]

    def reserve(
        self,
        *,
        claim_id: str,
        local_date: str,
        priority: TokenBudgetPriority | str,
        task_type: str,
        reserved_tokens: int,
        daily_limit: int,
        owner_reserve: int = 0,
        now_ts: int | None = None,
    ) -> TokenBudgetReserveResult:
        """在独立 `BEGIN IMMEDIATE` 事务内原子预留 Token 预算。

        - 若 `claim_id` 已存在：绝不重复扣减 `reserved_tokens`。当且仅当现存记录仍为 `reserved`
          且参数完全一致时幂等返回 `allowed=True, idempotent=True`；参数不一致返回 `claim_conflict`，
          已终态返回 `claim_already_finalized`；
        - 按优先级执行确定性限额：`background` 与 `group` 必须保留至少 `owner_reserve` 不被侵占，
          `owner_dm` 可消耗至 `daily_limit`；
        - 通过预检后惰性创建/更新当日 `token_budget_daily` 并插入 `status='reserved'` 的 claim。
        """
        norm_claim_id = _normalize_claim_id(claim_id)
        norm_date = _normalize_local_date(local_date)
        norm_priority = _normalize_priority(priority)
        norm_task_type = _normalize_task_type(task_type)
        norm_reserved = _normalize_non_negative_int("reserved_tokens", reserved_tokens)
        norm_daily_limit = _normalize_non_negative_int("daily_limit", daily_limit)
        norm_owner_reserve = _normalize_non_negative_int("owner_reserve", owner_reserve)
        if norm_owner_reserve > norm_daily_limit:
            raise ValueError(
                f"owner_reserve ({norm_owner_reserve}) 不能大于 daily_limit ({norm_daily_limit})"
            )
        ts = self._resolve_wall_ts(now_ts)
        ceiling = _ceiling_for_priority(
            norm_priority,
            daily_limit=norm_daily_limit,
            owner_reserve=norm_owner_reserve,
        )

        with self._lock:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing_row = self._conn.execute(
                    "SELECT * FROM token_budget_claims WHERE claim_id = ?",
                    (norm_claim_id,),
                ).fetchone()
                if existing_row is not None:
                    existing_claim = self._row_to_claim(existing_row)
                    daily = self._read_daily_in_tx(existing_claim.local_date)
                    self._conn.execute("COMMIT")
                    same_request = (
                        existing_claim.local_date == norm_date
                        and existing_claim.priority is norm_priority
                        and existing_claim.task_type == norm_task_type
                        and existing_claim.reserved_tokens == norm_reserved
                    )
                    existing_ceiling = _ceiling_for_priority(
                        existing_claim.priority,
                        daily_limit=norm_daily_limit,
                        owner_reserve=norm_owner_reserve,
                    )
                    remaining = max(0, existing_ceiling - daily.committed_tokens)
                    if existing_claim.status is not TokenBudgetClaimStatus.RESERVED:
                        return TokenBudgetReserveResult(
                            allowed=False,
                            reason="claim_already_finalized",
                            claim=existing_claim,
                            daily_usage=daily,
                            remaining_tokens=remaining,
                            idempotent=True,
                        )
                    if not same_request:
                        return TokenBudgetReserveResult(
                            allowed=False,
                            reason="claim_conflict",
                            claim=existing_claim,
                            daily_usage=daily,
                            remaining_tokens=remaining,
                            idempotent=True,
                        )
                    return TokenBudgetReserveResult(
                        allowed=True,
                        reason="idempotent_replay",
                        claim=existing_claim,
                        daily_usage=daily,
                        remaining_tokens=remaining,
                        idempotent=True,
                    )

                daily = self._read_daily_in_tx(norm_date)
                committed = daily.committed_tokens
                if committed + norm_reserved > ceiling:
                    self._conn.execute("COMMIT")
                    return TokenBudgetReserveResult(
                        allowed=False,
                        reason=_blocked_reason_for_priority(norm_priority),
                        claim=None,
                        daily_usage=daily,
                        remaining_tokens=max(0, ceiling - committed),
                        idempotent=False,
                    )

                self._conn.execute(
                    """
                    INSERT INTO token_budget_daily (
                        local_date, used_tokens, reserved_tokens, updated_at
                    ) VALUES (?, 0, ?, ?)
                    ON CONFLICT(local_date) DO UPDATE SET
                        reserved_tokens = token_budget_daily.reserved_tokens + excluded.reserved_tokens,
                        updated_at = excluded.updated_at
                    """,
                    (norm_date, norm_reserved, ts),
                )
                self._conn.execute(
                    """
                    INSERT INTO token_budget_claims (
                        claim_id,
                        local_date,
                        priority,
                        task_type,
                        reserved_tokens,
                        actual_tokens,
                        status,
                        created_at,
                        settled_at
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, 0)
                    """,
                    (
                        norm_claim_id,
                        norm_date,
                        norm_priority.value,
                        norm_task_type,
                        norm_reserved,
                        TokenBudgetClaimStatus.RESERVED.value,
                        ts,
                    ),
                )
                updated_daily = self._read_daily_in_tx(norm_date)
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        claim = TokenBudgetClaim(
            claim_id=norm_claim_id,
            local_date=norm_date,
            priority=norm_priority,
            task_type=norm_task_type,
            reserved_tokens=norm_reserved,
            actual_tokens=0,
            status=TokenBudgetClaimStatus.RESERVED,
            created_at=ts,
            settled_at=0,
        )
        return TokenBudgetReserveResult(
            allowed=True,
            reason="allowed",
            claim=claim,
            daily_usage=updated_daily,
            remaining_tokens=max(0, ceiling - updated_daily.committed_tokens),
            idempotent=False,
        )

    def settle(
        self,
        claim_id: str,
        actual_tokens: int,
        *,
        now_ts: int | None = None,
    ) -> TokenBudgetClaim:
        """结算已预留的 claim：`reserved -> settled`，累加 `used_tokens` 并释放原预留额。

        - 若 `actual_tokens > claim.reserved_tokens`，仍按完整真实后验用量写入 `used_tokens`
          （绝不低估实际消耗或滞留 `reserved` claim），`reserved_tokens` 按原预留额扣减并下限钳制 `>= 0`，
          后续 `reserve()` 按 `max(0, ceiling - committed)` 感知缩减后的剩余预算；
        - 若 claim 已以相同 `actual_tokens` 结算过，幂等返回现存记录且不重复累加 `used_tokens`；
        - 若 claim 已以不同 `actual_tokens` 结算过，或已处于 `released`/`aborted`，抛出 `ValueError`；
        - 若 claim 不存在，抛出 `LookupError`。
        """
        norm_id = _normalize_claim_id(claim_id)
        norm_actual = _normalize_non_negative_int("actual_tokens", actual_tokens)
        ts = self._resolve_wall_ts(now_ts)

        with self._lock:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM token_budget_claims WHERE claim_id = ?",
                    (norm_id,),
                ).fetchone()
                if row is None:
                    raise LookupError(f"token_budget_claim 不存在: {norm_id!r}")
                current = self._row_to_claim(row)
                if current.status is TokenBudgetClaimStatus.SETTLED:
                    if current.actual_tokens == norm_actual:
                        self._conn.execute("COMMIT")
                        return current
                    raise ValueError(
                        f"token_budget_claim {norm_id!r} 已以不同实际用量结算，禁止二次改写"
                    )
                if current.status is not TokenBudgetClaimStatus.RESERVED:
                    raise ValueError(
                        f"token_budget_claim {norm_id!r} 已处于终态 {current.status.value!r}，无法结算"
                    )

                self._conn.execute(
                    """
                    UPDATE token_budget_claims
                    SET status = ?,
                        actual_tokens = ?,
                        settled_at = ?
                    WHERE claim_id = ? AND status = ?
                    """,
                    (
                        TokenBudgetClaimStatus.SETTLED.value,
                        norm_actual,
                        ts,
                        norm_id,
                        TokenBudgetClaimStatus.RESERVED.value,
                    ),
                )
                self._conn.execute(
                    """
                    INSERT INTO token_budget_daily (
                        local_date, used_tokens, reserved_tokens, updated_at
                    ) VALUES (?, ?, 0, ?)
                    ON CONFLICT(local_date) DO UPDATE SET
                        used_tokens = token_budget_daily.used_tokens + excluded.used_tokens,
                        reserved_tokens = MAX(0, token_budget_daily.reserved_tokens - ?),
                        updated_at = excluded.updated_at
                    """,
                    (current.local_date, norm_actual, ts, current.reserved_tokens),
                )
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        return replace(
            current,
            status=TokenBudgetClaimStatus.SETTLED,
            actual_tokens=norm_actual,
            settled_at=ts,
        )

    def release(
        self,
        claim_id: str,
        *,
        now_ts: int | None = None,
    ) -> TokenBudgetClaim:
        """异常释放已预留的 claim：`reserved -> released`，归还预留额且不增加 `used_tokens`。

        - 若 claim 已处于 `released`，幂等返回现存记录且不重复扣减 `reserved_tokens`；
        - 若 claim 已处于 `settled` 或 `aborted`，抛出 `ValueError`；
        - 若 claim 不存在，抛出 `LookupError`。
        """
        norm_id = _normalize_claim_id(claim_id)
        ts = self._resolve_wall_ts(now_ts)

        with self._lock:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM token_budget_claims WHERE claim_id = ?",
                    (norm_id,),
                ).fetchone()
                if row is None:
                    raise LookupError(f"token_budget_claim 不存在: {norm_id!r}")
                current = self._row_to_claim(row)
                if current.status is TokenBudgetClaimStatus.RELEASED:
                    self._conn.execute("COMMIT")
                    return current
                if current.status is not TokenBudgetClaimStatus.RESERVED:
                    raise ValueError(
                        f"token_budget_claim {norm_id!r} 已处于终态 {current.status.value!r}，无法释放"
                    )

                self._conn.execute(
                    """
                    UPDATE token_budget_claims
                    SET status = ?,
                        actual_tokens = 0,
                        settled_at = ?
                    WHERE claim_id = ? AND status = ?
                    """,
                    (
                        TokenBudgetClaimStatus.RELEASED.value,
                        ts,
                        norm_id,
                        TokenBudgetClaimStatus.RESERVED.value,
                    ),
                )
                self._conn.execute(
                    """
                    UPDATE token_budget_daily
                    SET reserved_tokens = MAX(0, reserved_tokens - ?),
                        updated_at = ?
                    WHERE local_date = ?
                    """,
                    (current.reserved_tokens, ts, current.local_date),
                )
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        return replace(
            current,
            status=TokenBudgetClaimStatus.RELEASED,
            actual_tokens=0,
            settled_at=ts,
        )

    def recover_stale_claims(
        self,
        *,
        older_than_ts: int | None = None,
        now_ts: int | None = None,
    ) -> int:
        """恢复遗留 `status='reserved'` 的 claim 为 `aborted` 并释放对应日预留额。

        - 默认 `older_than_ts=None` 仅限进程启动阶段调用（确认当前无在途调用时，将全部遗留
          `reserved` claim 批量转为 `aborted`）；
        - 传入 `older_than_ts`（非负 Unix 秒）时，仅恢复 `created_at <= older_than_ts` 的陈旧
          `reserved` claim，保留更新的在途 `reserved` claim 及其预留额不受影响；
        - 返回本次恢复的 claim 条数；无匹配记录时幂等返回 `0`。
        """
        norm_cutoff = (
            _normalize_non_negative_int("older_than_ts", older_than_ts)
            if older_than_ts is not None
            else None
        )
        ts = self._resolve_wall_ts(now_ts)

        where_sql = "status = ?"
        where_params: list[object] = [TokenBudgetClaimStatus.RESERVED.value]
        if norm_cutoff is not None:
            where_sql += " AND created_at <= ?"
            where_params.append(norm_cutoff)

        with self._lock:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    f"""
                    SELECT claim_id, local_date, reserved_tokens
                    FROM token_budget_claims
                    WHERE {where_sql}
                    ORDER BY created_at ASC, claim_id ASC
                    """,
                    where_params,
                ).fetchall()
                if not rows:
                    self._conn.execute("COMMIT")
                    return 0

                release_by_date: dict[str, int] = {}
                for row in rows:
                    ld = str(row["local_date"])
                    release_by_date[ld] = release_by_date.get(ld, 0) + int(row["reserved_tokens"])

                self._conn.execute(
                    f"""
                    UPDATE token_budget_claims
                    SET status = ?,
                        settled_at = ?
                    WHERE {where_sql}
                    """,
                    [
                        TokenBudgetClaimStatus.ABORTED.value,
                        ts,
                        *where_params,
                    ],
                )
                for local_date, released_total in release_by_date.items():
                    self._conn.execute(
                        """
                        UPDATE token_budget_daily
                        SET reserved_tokens = MAX(0, reserved_tokens - ?),
                            updated_at = ?
                        WHERE local_date = ?
                        """,
                        (released_total, ts, local_date),
                    )
                self._conn.execute("COMMIT")
                return len(rows)
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
