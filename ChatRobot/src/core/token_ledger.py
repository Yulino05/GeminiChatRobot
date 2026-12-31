"""Thread-safe daily Token usage ledger with silent write degradation."""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

logger = logging.getLogger(__name__)

_SAFE_CATEGORY_RE = re.compile(r"[^A-Za-z0-9_.:-]+")
_SENSITIVE_CATEGORY_RE = re.compile(
    r"(?i)(?:api[_-]?key|secret|token|cookie|password|sessdata|refresh[_-]?token|bearer|authorization|aiza|sk-)"
)
_CTRL_CHARS_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f]+")


@dataclass(frozen=True)
class TokenUsageRecord:
    """脱敏的单次模型调用使用量记录。"""

    ts: int
    provider: str
    task_type: str
    model: str
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    latency_ms: int
    ok: bool = True
    error_category: str = ""
    schema_version: int = 1

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _safe_non_negative_int(value: object) -> int:
    try:
        return max(0, int(cast(Any, value or 0)))
    except (TypeError, ValueError):
        return 0


def _safe_label(value: object, max_len: int) -> str:
    cleaned = _CTRL_CHARS_RE.sub("", str(value or "")).strip()
    if _SENSITIVE_CATEGORY_RE.search(cleaned):
        return "redacted"
    return cleaned[:max_len]


def _safe_error_category(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if _SENSITIVE_CATEGORY_RE.search(raw):
        return "redacted"
    return _SAFE_CATEGORY_RE.sub("_", raw)[:80]


class TokenLedger:
    """按 UTC 日期追加 JSONL 账本，写入异常只记录 warning。"""

    def __init__(
        self,
        logs_dir: Path | str | None = None,
        *,
        path: Path | str | None = None,
        enabled: bool = True,
    ) -> None:
        if path is not None:
            candidate = Path(path)
            self._fixed_path = candidate if candidate.suffix else None
            self.logs_dir = candidate.parent if candidate.suffix else candidate
        else:
            self._fixed_path = None
            self.logs_dir = Path(logs_dir) if logs_dir is not None else Path("logs")
        self.enabled = bool(enabled)
        self._lock = threading.Lock()

    def _path_for(self, ts: int) -> Path:
        if self._fixed_path is not None:
            return self._fixed_path
        day = datetime.fromtimestamp(ts, tz=UTC).date().isoformat()
        return self.logs_dir / f"token_usage_{day}.jsonl"

    def _sanitize_record(self, record: TokenUsageRecord) -> TokenUsageRecord:
        return TokenUsageRecord(
            ts=_safe_non_negative_int(record.ts),
            provider=_safe_label(record.provider, 32),
            task_type=_safe_label(record.task_type, 64),
            model=_safe_label(record.model, 160),
            input_tokens=_safe_non_negative_int(record.input_tokens),
            cached_tokens=_safe_non_negative_int(record.cached_tokens),
            output_tokens=_safe_non_negative_int(record.output_tokens),
            latency_ms=_safe_non_negative_int(record.latency_ms),
            ok=bool(record.ok),
            error_category=_safe_error_category(record.error_category),
            schema_version=1,
        )

    def record(self, usage: TokenUsageRecord) -> None:
        """追加一条记录，账本不可用时不影响主流程。"""
        if not self.enabled:
            return
        safe_usage = self._sanitize_record(usage)
        try:
            payload = json.dumps(
                safe_usage.to_dict(),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            with self._lock:
                target = self._path_for(safe_usage.ts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write(payload)
                    handle.write("\n")
        except Exception as exc:
            logger.warning("Token 账本写入失败，已静默忽略: %s", type(exc).__name__)

    def write(self, usage: TokenUsageRecord) -> None:
        """兼容语义明确的写入别名。"""
        self.record(usage)
