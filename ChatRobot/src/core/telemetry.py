"""默认关闭的脱敏运行遥测与数据轨 D2 B 站热评被动采集器（v0.6.4 Phase 5）。

职责与边界：
- `TelemetryWriter`：默认关闭（0 目录/0 文件创建）；仅在启用且首次写入时懒生成持久化 `<base_dir>/.salt`
  （支持单测注入 `salt`），按 UTC 日期分片输出纯标量特征 + 加盐哈希 `scope_hash` + 状态标签 JSONL，
  严禁落盘正文、昵称、原始 ID、凭证或 `owner_signal_note`；
- `BiliHotCommentCollector`：默认关闭（0 目录/0 文件创建）；复用 `VideoWatcherReader.read_video()`
  已拉取的最多 8 条热评做零额外请求被动采集，严格丢弃作者/UID，清洗 `@提及`、URL、BVID、6 位以上连续数字与敏感凭证，
  按清洗后文本 SHA-256 在内存及当日分片去重；
- 两者均支持热重载配置更新、TTL 过期分片自动清理，以及写盘异常 100% 静默降级不阻断主流程；
- 对外入口：`TELEMETRY_ALLOWED_KEYS`、`HOT_COMMENT_ALLOWED_KEYS`、`TelemetryRecord`、
  `TelemetryWriter`、`BiliHotCommentCollector`、`sanitize_hot_comment_text`。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import secrets
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MIN_TELEMETRY_TTL_DAYS: int = 1
MAX_TELEMETRY_TTL_DAYS: int = 90
DEFAULT_TELEMETRY_TTL_DAYS: int = 14

MIN_HOT_COMMENT_TTL_DAYS: int = 1
MAX_HOT_COMMENT_TTL_DAYS: int = 180
DEFAULT_HOT_COMMENT_TTL_DAYS: int = 30
MAX_PASSIVE_HOT_COMMENTS_PER_VIDEO: int = 8
MIN_CLEANED_COMMENT_CHARS: int = 4

TELEMETRY_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "ts",
        "interaction_mode",
        "scope_hash",
        "activity_mode",
        "mood_fast",
        "mood_slow",
        "attention_load",
        "provocation_score",
        "replied",
    }
)
HOT_COMMENT_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "ts",
        "video_hash",
        "likes",
        "text",
        "text_hash",
        "collected_date",
    }
)

_ALLOWED_INTERACTION_MODES: frozenset[str] = frozenset(
    {
        "realtime_group",
        "private_im",
        "passive_consume",
        "public_comment",
        "unknown",
    }
)
_ALLOWED_ACTIVITY_MODES: frozenset[str] = frozenset(
    {
        "活跃",
        "摸鱼",
        "犯困",
        "休眠",
        "unknown",
    }
)
_SCOPE_HASH_HEX_RE = re.compile(r"^[0-9a-f]{16}$")
_TELEMETRY_SHARD_RE = re.compile(r"^telemetry_(\d{4}-\d{2}-\d{2})\.jsonl$")
_HOT_COMMENT_SHARD_RE = re.compile(r"^bili_hot_comments_(\d{4}-\d{2}-\d{2})\.jsonl$")

# D2 热评脱敏正则（先洗 URL/短链，再洗 @提及、BVID、敏感凭证键值对/密钥前缀与 >=6 位连续数字）
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_B23_SHORT_URL_RE = re.compile(r"\bb23\.tv/\S+", re.IGNORECASE)
_AT_MENTION_RE = re.compile(r"@[^\s@:：,，。!！?？]+")
_BVID_RE = re.compile(r"BV[0-9A-Za-z]{10}")
_CREDENTIAL_KV_RE = re.compile(
    r"(?i)\b(?:sessdata|bili_jct|dedeuserid|ac_time_value|cookie|set-cookie|"
    r"authorization|bearer|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"secret|password)\s*(?:[:=]\s*\S+|\s+[A-Za-z0-9._~+/=-]{8,})?"
)
_CREDENTIAL_TOKEN_RE = re.compile(r"\b(?:AIza[0-9A-Za-z_-]{16,}|sk-[0-9A-Za-z_-]{12,})\b")
_LONG_DIGITS_RE = re.compile(r"\d{6,}")
_WHITESPACE_RE = re.compile(r"\s+")


def _clamp_int(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def _safe_finite_float(value: float, *, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return round(num, 4)


def _safe_utc_ts(now_ts: int | None) -> int:
    if now_ts is None:
        return int(time.time())
    try:
        return max(0, int(now_ts))
    except (TypeError, ValueError):
        return int(time.time())


def _utc_date_from_ts(ts: int) -> date:
    return datetime.fromtimestamp(max(0, int(ts)), tz=UTC).date()


def _cleanup_expired_shards(
    directory: Path,
    pattern: re.Pattern[str],
    *,
    current_date: date,
    ttl_days: int,
) -> int:
    if not directory.is_dir():
        return 0
    removed = 0
    eff_ttl = max(1, int(ttl_days))
    for entry in directory.iterdir():
        if not entry.is_file():
            continue
        matched = pattern.fullmatch(entry.name)
        if matched is None:
            continue
        try:
            shard_date = date.fromisoformat(matched.group(1))
        except ValueError:
            continue
        if (current_date - shard_date).days > eff_ttl:
            try:
                entry.unlink()
                removed += 1
            except OSError:
                continue
    return removed


def sanitize_hot_comment_text(raw_text: str) -> str:
    """清洗 B 站热评文本中的 `@提及`、URL、短链、BVID、敏感凭证及 6 位以上连续数字。"""
    text = str(raw_text or "")
    if not text:
        return ""
    text = _URL_RE.sub(" ", text)
    text = _B23_SHORT_URL_RE.sub(" ", text)
    text = _AT_MENTION_RE.sub(" ", text)
    text = _BVID_RE.sub(" ", text)
    text = _CREDENTIAL_KV_RE.sub(" ", text)
    text = _CREDENTIAL_TOKEN_RE.sub(" ", text)
    text = _LONG_DIGITS_RE.sub(" ", text)
    # 清理残余孤立 @ 符号并折叠空白
    text = text.replace("@", " ")
    return _WHITESPACE_RE.sub(" ", text).strip()


@dataclass(frozen=True)
class TelemetryRecord:
    """单行脱敏运行遥测不可变记录（严格限定 9 个允许字段）。"""

    ts: int
    interaction_mode: str
    scope_hash: str
    activity_mode: str
    mood_fast: float
    mood_slow: float
    attention_load: float
    provocation_score: float
    replied: bool

    def to_json_dict(self) -> dict[str, object]:
        return {
            "ts": self.ts,
            "interaction_mode": self.interaction_mode,
            "scope_hash": self.scope_hash,
            "activity_mode": self.activity_mode,
            "mood_fast": self.mood_fast,
            "mood_slow": self.mood_slow,
            "attention_load": self.attention_load,
            "provocation_score": self.provocation_score,
            "replied": self.replied,
        }


class TelemetryWriter:
    """默认关闭的脱敏运行遥测 JSONL 写入器（首次启用写入时懒持久化本地随机盐）。"""

    def __init__(
        self,
        base_dir: Path | str | None = None,
        *,
        enabled: bool = False,
        ttl_days: int = DEFAULT_TELEMETRY_TTL_DAYS,
        salt: str | None = None,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else (Path("runtime") / "telemetry")
        self.enabled = bool(enabled)
        self.ttl_days = _clamp_int(ttl_days, MIN_TELEMETRY_TTL_DAYS, MAX_TELEMETRY_TTL_DAYS)
        self._injected_salt: str | None = (
            salt.strip() if (isinstance(salt, str) and salt.strip()) else None
        )
        self._cached_salt: str | None = self._injected_salt
        self._lock = threading.Lock()

    def update_config(
        self,
        *,
        enabled: bool | None = None,
        ttl_days: int | None = None,
    ) -> None:
        """热重载更新开关与保留天数（不创建任何目录或文件）。"""
        with self._lock:
            if enabled is not None:
                self.enabled = bool(enabled)
            if ttl_days is not None:
                self.ttl_days = _clamp_int(
                    ttl_days,
                    MIN_TELEMETRY_TTL_DAYS,
                    MAX_TELEMETRY_TTL_DAYS,
                )

    @staticmethod
    def compute_scope_hash(session_id: str, *, salt: str) -> str:
        raw = f"{salt}:{str(session_id or '').strip()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _ensure_salt_unlocked(self) -> str:
        if self._cached_salt:
            return self._cached_salt
        self.base_dir.mkdir(parents=True, exist_ok=True)
        salt_path = self.base_dir / ".salt"
        if salt_path.is_file():
            existing = salt_path.read_text(encoding="utf-8").strip()
            if len(existing) >= 32:
                self._cached_salt = existing
                return existing
        generated = secrets.token_hex(32)
        salt_path.write_text(generated + "\n", encoding="utf-8")
        self._cached_salt = generated
        return generated

    @staticmethod
    def _sanitize_interaction_mode(raw: str) -> str:
        cleaned = str(raw or "").strip().lower()
        return cleaned if cleaned in _ALLOWED_INTERACTION_MODES else "unknown"

    @staticmethod
    def _sanitize_activity_mode(raw: str) -> str:
        cleaned = str(raw or "").strip()
        return cleaned if cleaned in _ALLOWED_ACTIVITY_MODES else "unknown"

    def record(
        self,
        *,
        session_id: str = "",
        interaction_mode: str = "unknown",
        activity_mode: str = "unknown",
        mood_fast: float = 0.0,
        mood_slow: float = 60.0,
        attention_load: float = 0.0,
        provocation_score: float = 0.0,
        replied: bool = False,
        now_ts: int | None = None,
        entry: TelemetryRecord | None = None,
    ) -> TelemetryRecord | None:
        """追加单条脱敏运行遥测记录；关闭时零开销返回 `None`，写盘异常静默忽略。"""
        if not self.enabled:
            return None
        try:
            with self._lock:
                if not self.enabled:
                    return None
                salt = self._ensure_salt_unlocked()
                if entry is not None:
                    ts = _safe_utc_ts(entry.ts)
                    raw_hash = str(entry.scope_hash or "").strip().lower()
                    scope_hash = (
                        raw_hash
                        if _SCOPE_HASH_HEX_RE.fullmatch(raw_hash)
                        else self.compute_scope_hash(session_id, salt=salt)
                    )
                    safe_record = TelemetryRecord(
                        ts=ts,
                        interaction_mode=self._sanitize_interaction_mode(entry.interaction_mode),
                        scope_hash=scope_hash,
                        activity_mode=self._sanitize_activity_mode(entry.activity_mode),
                        mood_fast=_safe_finite_float(entry.mood_fast),
                        mood_slow=_safe_finite_float(entry.mood_slow, default=60.0),
                        attention_load=_safe_finite_float(entry.attention_load),
                        provocation_score=_safe_finite_float(entry.provocation_score),
                        replied=bool(entry.replied),
                    )
                else:
                    ts = _safe_utc_ts(now_ts)
                    safe_record = TelemetryRecord(
                        ts=ts,
                        interaction_mode=self._sanitize_interaction_mode(interaction_mode),
                        scope_hash=self.compute_scope_hash(session_id, salt=salt),
                        activity_mode=self._sanitize_activity_mode(activity_mode),
                        mood_fast=_safe_finite_float(mood_fast),
                        mood_slow=_safe_finite_float(mood_slow, default=60.0),
                        attention_load=_safe_finite_float(attention_load),
                        provocation_score=_safe_finite_float(provocation_score),
                        replied=bool(replied),
                    )

                current_day = _utc_date_from_ts(safe_record.ts)
                self.base_dir.mkdir(parents=True, exist_ok=True)
                shard_path = self.base_dir / f"telemetry_{current_day.isoformat()}.jsonl"
                payload = json.dumps(
                    safe_record.to_json_dict(),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                with shard_path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(payload)
                    fh.write("\n")
                _cleanup_expired_shards(
                    self.base_dir,
                    _TELEMETRY_SHARD_RE,
                    current_date=current_day,
                    ttl_days=self.ttl_days,
                )
                return safe_record
        except Exception as exc:
            logger.warning("运行遥测写入失败，已静默忽略: %s", type(exc).__name__)
            return None


class BiliHotCommentCollector:
    """默认关闭的数据轨 D2 B 站热评被动脱敏采集器（零额外网络请求）。"""

    def __init__(
        self,
        base_dir: Path | str | None = None,
        *,
        enabled: bool = False,
        ttl_days: int = DEFAULT_HOT_COMMENT_TTL_DAYS,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else (Path("runtime") / "datasets")
        self.enabled = bool(enabled)
        self.ttl_days = _clamp_int(
            ttl_days,
            MIN_HOT_COMMENT_TTL_DAYS,
            MAX_HOT_COMMENT_TTL_DAYS,
        )
        self._seen_hashes_by_date: dict[str, set[str]] = {}
        self._lock = threading.Lock()

    def update_config(
        self,
        *,
        enabled: bool | None = None,
        ttl_days: int | None = None,
    ) -> None:
        """热重载更新采集开关与保留天数（不创建任何目录或文件）。"""
        with self._lock:
            if enabled is not None:
                self.enabled = bool(enabled)
            if ttl_days is not None:
                self.ttl_days = _clamp_int(
                    ttl_days,
                    MIN_HOT_COMMENT_TTL_DAYS,
                    MAX_HOT_COMMENT_TTL_DAYS,
                )

    @staticmethod
    def compute_video_hash(video_ref_id: str) -> str:
        clean_ref = str(video_ref_id or "").strip()
        return hashlib.sha256(clean_ref.encode("utf-8")).hexdigest()[:16]

    def _get_day_seen_hashes_unlocked(self, day_str: str, shard_path: Path) -> set[str]:
        existing_set = self._seen_hashes_by_date.get(day_str)
        if existing_set is not None:
            return existing_set
        loaded: set[str] = set()
        if shard_path.is_file():
            try:
                for raw_line in shard_path.read_text(encoding="utf-8").splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict):
                        th = str(obj.get("text_hash") or "").strip().lower()
                        if th:
                            loaded.add(th)
            except OSError:
                pass
        # 仅保留最近 3 个活跃日分片的内存去重集合，防止常驻内存无限增长
        if len(self._seen_hashes_by_date) >= 3:
            oldest_key = sorted(self._seen_hashes_by_date.keys())[0]
            self._seen_hashes_by_date.pop(oldest_key, None)
        self._seen_hashes_by_date[day_str] = loaded
        return loaded

    def collect(
        self,
        video_ref_id: str,
        comments: Sequence[Any],
        *,
        now_ts: int | None = None,
    ) -> int:
        """对单次视频阅读已拉取的热评（最多前 8 条）脱敏去重落盘，返回新增写入行数。"""
        if not self.enabled:
            return 0
        try:
            with self._lock:
                if not self.enabled:
                    return 0
                ts = _safe_utc_ts(now_ts)
                current_day = _utc_date_from_ts(ts)
                day_str = current_day.isoformat()
                video_hash = self.compute_video_hash(video_ref_id)
                shard_path = self.base_dir / f"bili_hot_comments_{day_str}.jsonl"
                seen_hashes = self._get_day_seen_hashes_unlocked(day_str, shard_path)

                lines_to_write: list[str] = []
                for comment in list(comments)[:MAX_PASSIVE_HOT_COMMENTS_PER_VIDEO]:
                    # 严格只读取 content 与 likes，物理丢弃 author / mid 等身份字段
                    raw_content = str(getattr(comment, "content", "") or "")
                    cleaned = sanitize_hot_comment_text(raw_content)
                    if len(cleaned) < MIN_CLEANED_COMMENT_CHARS:
                        continue
                    text_hash = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
                    if text_hash in seen_hashes:
                        continue
                    seen_hashes.add(text_hash)
                    raw_likes = getattr(comment, "likes", 0)
                    try:
                        likes = max(0, int(raw_likes or 0))
                    except (TypeError, ValueError):
                        likes = 0
                    row_dict: dict[str, object] = {
                        "ts": ts,
                        "video_hash": video_hash,
                        "likes": likes,
                        "text": cleaned,
                        "text_hash": text_hash,
                        "collected_date": day_str,
                    }
                    lines_to_write.append(
                        json.dumps(row_dict, ensure_ascii=False, separators=(",", ":"))
                    )

                if lines_to_write:
                    self.base_dir.mkdir(parents=True, exist_ok=True)
                    with shard_path.open("a", encoding="utf-8", newline="\n") as fh:
                        fh.write("\n".join(lines_to_write))
                        fh.write("\n")

                _cleanup_expired_shards(
                    self.base_dir,
                    _HOT_COMMENT_SHARD_RE,
                    current_date=current_day,
                    ttl_days=self.ttl_days,
                )
                return len(lines_to_write)
        except Exception as exc:
            logger.warning("D2 B 站热评被动采集落盘失败，已静默忽略: %s", type(exc).__name__)
            return 0
