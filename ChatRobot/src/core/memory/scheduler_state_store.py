"""通用窄 JSON 调度运行态 SQLite 仓储（schema v9）。

职责与边界：
- 管理 `scheduler_runtime_state` 表，按带稳定命名空间前缀的 `state_key`（当前使用 `scheduler:*`，
  预留 `cognitive:*` 供后续版本复用，本模块不写任何业务逻辑）存取紧凑 JSON 对象；
- 严格校验 `state_key`（长度 1..128、命名空间前缀、`[A-Za-z0-9:._-]`）、`payload` 必须为合法 JSON 对象
  且 UTF-8 编码体积不超过 `8192` 字节，拒收敏感凭证键、用户身份/正文键与 `monotonic` 绝对值键；
- 写操作严格采用单 key 原子 `INSERT ... ON CONFLICT(state_key) DO UPDATE`，不同 `state_key`
  并发更新互不覆盖；
- 对外入口：`ALLOWED_STATE_KEY_PREFIXES`、`MAX_STATE_KEY_CHARS`、`MAX_PAYLOAD_JSON_BYTES`、
  `SchedulerStateRecord`、`SchedulerStateRepository`。
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from core.memory.database import BaseRepository

MAX_STATE_KEY_CHARS: int = 128
MAX_PAYLOAD_JSON_BYTES: int = 8192
ALLOWED_STATE_KEY_PREFIXES: tuple[str, ...] = ("scheduler:", "cognitive:")

_STATE_KEY_RE = re.compile(rf"\A[A-Za-z0-9:._-]{{1,{MAX_STATE_KEY_CHARS}}}\Z")
_KEY_PREFIX_RE = re.compile(rf"\A[A-Za-z0-9:._-]{{1,{MAX_STATE_KEY_CHARS}}}\Z")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SEGMENT_SPLIT_RE = re.compile(r"[^a-z0-9]+")

_FORBIDDEN_FIELD_SEGMENTS: frozenset[str] = frozenset(
    {
        "cookie",
        "cookies",
        "sessdata",
        "password",
        "passwd",
        "secret",
        "secrets",
        "token",
        "tokens",
        "prompt",
        "prompts",
        "message",
        "messages",
        "content",
        "contents",
        "nickname",
        "nicknames",
        "qq",
        "uid",
        "authorization",
        "bearer",
        "dedeuserid",
        "apikey",
        "userid",
        "groupid",
    }
)
_FORBIDDEN_FIELD_COMPOUNDS: tuple[str, ...] = (
    "monotonic",
    "api_key",
    "apikey",
    "bili_jct",
    "refresh_token",
    "access_token",
    "private_key",
    "wbi_key",
    "set_cookie",
    "user_id",
    "userid",
    "group_id",
    "groupid",
    "sessdata",
)
_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)\b(cookie|set-cookie|authorization|bearer|api[_-]?key|secret|password|"
    r"access[_-]?token|refresh[_-]?token|sessdata|bili_jct|dedeuserid)\s*([:=])\s*[^\s;,\"']+"
)


def _normalize_non_negative_int(field_name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} 必须为整数")
    if value < 0:
        raise ValueError(f"{field_name} 不能为负数: {value}")
    return value


def _check_forbidden_key_name(field_label: str, key: str) -> None:
    lowered = key.lower()
    normalized = lowered.replace("-", "_").replace(".", "_")
    for compound in _FORBIDDEN_FIELD_COMPOUNDS:
        if compound in normalized:
            raise ValueError(f"{field_label} 严禁包含禁止字段名: {key!r}")
    segments = [seg for seg in _SEGMENT_SPLIT_RE.split(lowered) if seg]
    for seg in segments:
        if seg in _FORBIDDEN_FIELD_SEGMENTS:
            raise ValueError(f"{field_label} 严禁包含禁止字段名: {key!r}")


def _normalize_state_key(state_key: str) -> str:
    if not isinstance(state_key, str):
        raise TypeError("state_key 必须为字符串")
    if not _STATE_KEY_RE.fullmatch(state_key):
        raise ValueError(
            f"state_key 必须为 1..{MAX_STATE_KEY_CHARS} 字符且仅含 [A-Za-z0-9:._-]，严禁空值或控制字符"
        )
    matched_prefix = next(
        (prefix for prefix in ALLOWED_STATE_KEY_PREFIXES if state_key.startswith(prefix)),
        None,
    )
    if matched_prefix is None:
        allowed = ", ".join(ALLOWED_STATE_KEY_PREFIXES)
        raise ValueError(f"state_key 必须以允许的命名空间前缀开头 ({allowed}): {state_key!r}")
    suffix = state_key[len(matched_prefix) :]
    if not suffix or suffix.startswith(":") or suffix.endswith(":") or "::" in suffix:
        raise ValueError(f"state_key 命名空间后缀格式非法: {state_key!r}")
    _check_forbidden_key_name("state_key", suffix)
    return state_key


def _normalize_key_prefix(prefix: str) -> str:
    if not isinstance(prefix, str):
        raise TypeError("prefix 必须为字符串")
    if not _KEY_PREFIX_RE.fullmatch(prefix):
        raise ValueError(
            f"prefix 必须为 1..{MAX_STATE_KEY_CHARS} 字符且仅含 [A-Za-z0-9:._-]: {prefix!r}"
        )
    return prefix


def _validate_and_copy_json_value(value: Any, *, path: str) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"payload 字段 {path} 不允许 NaN 或 Infinity")
        return value
    if isinstance(value, str):
        if _SENSITIVE_VALUE_RE.search(value):
            raise ValueError(f"payload 字段 {path} 严禁包含敏感凭证键值")
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str) or not k or _CONTROL_CHAR_RE.search(k):
                raise ValueError(f"payload 对象键必须为非空且不含控制字符的字符串: {k!r}")
            _check_forbidden_key_name(f"payload 键 ({path}.{k})", k)
            result[k] = _validate_and_copy_json_value(v, path=f"{path}.{k}")
        return result
    if isinstance(value, (list, tuple)):
        return [
            _validate_and_copy_json_value(item, path=f"{path}[{idx}]")
            for idx, item in enumerate(value)
        ]
    raise TypeError(f"payload 字段 {path} 包含不支持的 JSON 类型: {type(value).__name__}")


def _serialize_narrow_payload(payload: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    if not isinstance(payload, Mapping):
        raise TypeError("payload 必须为 JSON 对象 (dict / Mapping)")
    validated = _validate_and_copy_json_value(payload, path="$")
    assert isinstance(validated, dict)
    payload_json = json.dumps(
        validated,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    encoded_len = len(payload_json.encode("utf-8"))
    if encoded_len > MAX_PAYLOAD_JSON_BYTES:
        raise ValueError(
            f"payload_json UTF-8 体积超限: {encoded_len} bytes > {MAX_PAYLOAD_JSON_BYTES} bytes"
        )
    return payload_json, validated


def _escape_like_prefix(prefix: str) -> str:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


@dataclass(frozen=True)
class SchedulerStateRecord:
    """单个 `state_key` 对应的窄 JSON 调度运行态记录。"""

    state_key: str
    payload: dict[str, Any]
    updated_at: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "state_key", _normalize_state_key(self.state_key))
        _, validated = _serialize_narrow_payload(self.payload)
        object.__setattr__(self, "payload", validated)
        object.__setattr__(
            self,
            "updated_at",
            _normalize_non_negative_int("updated_at", self.updated_at),
        )


class SchedulerStateRepository(BaseRepository):
    """负责 `scheduler_runtime_state` 的单 key 原子窄 JSON 持久化存取。"""

    @staticmethod
    def _resolve_wall_ts(now_ts: int | None) -> int:
        if now_ts is None:
            return int(time.time())
        return _normalize_non_negative_int("now_ts", now_ts)

    def save_state(
        self,
        state_key: str,
        payload: Mapping[str, Any],
        *,
        now_ts: int | None = None,
    ) -> SchedulerStateRecord:
        """以单 key 原子 `INSERT ... ON CONFLICT(state_key) DO UPDATE` 写入窄 JSON 对象。"""
        norm_key = _normalize_state_key(state_key)
        payload_json, validated_copy = _serialize_narrow_payload(payload)
        ts = self._resolve_wall_ts(now_ts)

        with self._lock:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO scheduler_runtime_state (state_key, payload_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(state_key) DO UPDATE SET
                        payload_json = excluded.payload_json,
                        updated_at = excluded.updated_at
                    """,
                    (norm_key, payload_json, ts),
                )
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        return SchedulerStateRecord(
            state_key=norm_key,
            payload=validated_copy,
            updated_at=ts,
        )

    def get_state(self, state_key: str) -> SchedulerStateRecord | None:
        """按 `state_key` 读取窄 JSON 运行态记录；不存在时返回 `None`。"""
        norm_key = _normalize_state_key(state_key)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT state_key, payload_json, updated_at
                FROM scheduler_runtime_state
                WHERE state_key = ?
                """,
                (norm_key,),
            ).fetchone()
        if row is None:
            return None
        raw_json = str(row["payload_json"])
        if len(raw_json.encode("utf-8")) > MAX_PAYLOAD_JSON_BYTES:
            raise ValueError(f"scheduler_runtime_state[{norm_key}] payload_json 体积超限")
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"scheduler_runtime_state[{norm_key}] payload_json 不是合法 JSON"
            ) from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"scheduler_runtime_state[{norm_key}] payload_json 必须为 JSON 对象")
        return SchedulerStateRecord(
            state_key=str(row["state_key"]),
            payload=parsed,
            updated_at=int(row["updated_at"]),
        )

    def get_payload(self, state_key: str) -> dict[str, Any] | None:
        """按 `state_key` 读取窄 JSON 字典负载；不存在时返回 `None`。"""
        record = self.get_state(state_key)
        return record.payload if record is not None else None

    def delete_state(self, state_key: str) -> bool:
        """删除单个 `state_key` 的持久化运行态记录，返回是否实际删除了行。"""
        norm_key = _normalize_state_key(state_key)
        with self._lock:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._conn.execute(
                    "DELETE FROM scheduler_runtime_state WHERE state_key = ?",
                    (norm_key,),
                )
                self._conn.execute("COMMIT")
                return cursor.rowcount > 0
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def list_keys(self, prefix: str | None = None) -> list[str]:
        """按字典序返回已持久化的 `state_key` 列表，支持按命名空间前缀筛选。"""
        with self._lock:
            if prefix is None:
                rows = self._conn.execute(
                    "SELECT state_key FROM scheduler_runtime_state ORDER BY state_key ASC"
                ).fetchall()
            else:
                norm_prefix = _normalize_key_prefix(prefix)
                rows = self._conn.execute(
                    """
                    SELECT state_key
                    FROM scheduler_runtime_state
                    WHERE state_key LIKE ? ESCAPE '\\'
                    ORDER BY state_key ASC
                    """,
                    (_escape_like_prefix(norm_prefix),),
                ).fetchall()
        return [str(row["state_key"]) for row in rows]
