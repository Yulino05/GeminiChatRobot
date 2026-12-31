"""只读诊断核心模型、报告契约与严格脱敏规则（供应商无关）。

职责与边界：
- 仅依赖 Python 标准库，严禁导入 `integrations/*`、`adapters/*` 或 `tools/*`；
- 定义 `DoctorStatus`、`DoctorMode`、`DoctorCheckResult`、`DoctorReport`（`schema_version=1`）
  与统一脱敏函数 `sanitize_error_category()`、`sanitize_text()`、`assert_no_sensitive_leaks()`；
- 禁止输出凭证值、Cookie、SESSDATA、WBI 密钥、API Key、消息正文、昵称、用户 ID 或完整绝对路径。
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

DOCTOR_SCHEMA_VERSION: int = 1
MAX_CHECK_NAME_CHARS: int = 64
MAX_ERROR_CATEGORY_CHARS: int = 64
MAX_ADVICE_CHARS: int = 180

_CONTROL_WS_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f]+")
_CHECK_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_ERROR_CATEGORY_SANITIZE_RE = re.compile(r"[^a-z0-9_.:-]+")

_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b(cookie|set-cookie|authorization|api[_-]?key|gemini_api_key|"
    r"openai_compat_api_key|napcat_access_token|access[_-]?token|refresh[_-]?token|"
    r"sessdata|bili_jct|dedeuserid|dede_user_id|buvid3|w_rid|img_key|sub_key|"
    r"mixin_key|secret|password|token|user_id|nickname|sender_mid|owner_qq|uid|mid)"
    r"\s*([:=])\s*[^\s;,\"')\]}]+"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}")
_API_KEY_LITERAL_RE = re.compile(r"\b(?:AIza[0-9A-Za-z_-]{16,}|sk-[0-9A-Za-z_-]{16,})\b")
_WINDOWS_UNC_PATH_RE = re.compile(r"\\\\[A-Za-z0-9_.-]+\\[^\s\"'`,;)\]}]+")
_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'`,;)\]}]*")
_POSIX_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.:-])/(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]*")
_NAMESPACED_ID_RE = re.compile(
    r"(?i)\b(?:qq|bilibili|discord|telegram):(?:user|group|private|thread|feed):[^\s,;)\]}]+"
)

_LEAK_DETECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sensitive_kv", _SENSITIVE_KV_RE),
    ("bearer_token", _BEARER_TOKEN_RE),
    ("api_key_literal", _API_KEY_LITERAL_RE),
    ("windows_unc_path", _WINDOWS_UNC_PATH_RE),
    ("windows_drive_path", _WINDOWS_DRIVE_PATH_RE),
    ("posix_abs_path", _POSIX_ABS_PATH_RE),
    ("namespaced_id", _NAMESPACED_ID_RE),
)


class DoctorStatus(StrEnum):
    """单项诊断检查状态枚举。"""

    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    SKIPPED = "SKIPPED"


class DoctorMode(StrEnum):
    """诊断运行模式（默认离线只读；`live` 仅开启显式网络读取）。"""

    OFFLINE = "offline"
    LIVE = "live"


def sanitize_error_category(raw: str) -> str:
    """将错误类别归一化为脱敏小写短标识，阻断原始异常全文与敏感值透出。"""
    if not raw:
        return ""
    collapsed = _CONTROL_WS_RE.sub("_", str(raw).strip().lower())
    cleaned = _ERROR_CATEGORY_SANITIZE_RE.sub("_", collapsed).strip("_.:-")
    return cleaned[:MAX_ERROR_CATEGORY_CHARS]


def sanitize_text(text: str, *, max_chars: int = MAX_ADVICE_CHARS) -> str:
    """脱敏诊断建议文本，移除控制字符、凭证键值、令牌、完整绝对路径与命名空间 ID。"""
    if not text:
        return ""
    cleaned = _CONTROL_WS_RE.sub(" ", str(text)).strip()
    if not cleaned:
        return ""
    cleaned = _SENSITIVE_KV_RE.sub(r"\1\2[REDACTED]", cleaned)
    cleaned = _BEARER_TOKEN_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _API_KEY_LITERAL_RE.sub("[SECRET_REDACTED]", cleaned)
    cleaned = _WINDOWS_UNC_PATH_RE.sub("[PATH_REDACTED]", cleaned)
    cleaned = _WINDOWS_DRIVE_PATH_RE.sub("[PATH_REDACTED]", cleaned)
    cleaned = _POSIX_ABS_PATH_RE.sub("[PATH_REDACTED]", cleaned)
    cleaned = _NAMESPACED_ID_RE.sub("[ID_REDACTED]", cleaned)
    return cleaned[: max(1, int(max_chars))].strip()


def assert_no_sensitive_leaks(
    payload: str,
    *,
    secrets: Sequence[str] = (),
) -> None:
    """断言诊断输出中不存在已知敏感值、凭证键值对、命名空间 ID 或完整绝对路径。"""
    for secret in secrets:
        needle = str(secret or "").strip()
        if needle and needle in payload:
            raise ValueError("诊断输出包含未脱敏的敏感明文")
    for label, pattern in _LEAK_DETECTION_PATTERNS:
        for match in pattern.finditer(payload):
            matched = match.group(0)
            if (
                matched.endswith("=[REDACTED]")
                or matched.endswith(":[REDACTED]")
                or matched.lower() == "bearer [redacted]"
            ):
                continue
            raise ValueError(f"诊断输出命中敏感模式: {label}")


@dataclass(frozen=True)
class DoctorCheckResult:
    """单项只读诊断检查结果（自动归一化并执行脱敏）。"""

    name: str
    status: DoctorStatus
    error_category: str = ""
    advice: str = ""

    def __post_init__(self) -> None:
        normalized_name = str(self.name or "").strip().lower()
        if not normalized_name or not _CHECK_NAME_RE.fullmatch(normalized_name):
            raise ValueError(f"非法的诊断检查名称: {self.name!r}")
        status = (
            self.status
            if isinstance(self.status, DoctorStatus)
            else DoctorStatus(str(self.status).strip().upper())
        )
        object.__setattr__(self, "name", normalized_name)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "error_category", sanitize_error_category(self.error_category))
        object.__setattr__(self, "advice", sanitize_text(self.advice, max_chars=MAX_ADVICE_CHARS))

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "status": self.status.value,
            "error_category": self.error_category,
            "advice": self.advice,
        }


@dataclass(frozen=True)
class DoctorReport:
    """只读诊断总报告（schema_version=1），支持 JSON 序列化与退出码计算。"""

    mode: DoctorMode | str = DoctorMode.OFFLINE
    checks: tuple[DoctorCheckResult, ...] = ()
    schema_version: int = DOCTOR_SCHEMA_VERSION

    def __post_init__(self) -> None:
        normalized_mode = (
            self.mode
            if isinstance(self.mode, DoctorMode)
            else DoctorMode(str(self.mode).strip().lower())
        )
        if self.schema_version != DOCTOR_SCHEMA_VERSION:
            raise ValueError(f"不支持的 doctor schema_version: {self.schema_version!r}")
        object.__setattr__(self, "mode", normalized_mode)
        object.__setattr__(self, "checks", tuple(self.checks))

    @property
    def summary(self) -> dict[str, int]:
        counts = {"pass": 0, "warn": 0, "fail": 0, "skipped": 0}
        for check in self.checks:
            counts[check.status.value.lower()] += 1
        return counts

    @property
    def exit_code(self) -> int:
        """退出码契约：无 FAIL 返回 0，至少一个 FAIL 返回 1。"""
        return 1 if self.summary["fail"] > 0 else 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "mode": self.mode.value if isinstance(self.mode, DoctorMode) else str(self.mode),
            "checks": [check.to_dict() for check in self.checks],
            "summary": self.summary,
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def format_text(self) -> str:
        lines: list[str] = []
        mode_value = self.mode.value if isinstance(self.mode, DoctorMode) else str(self.mode)
        lines.append(f"MUAI Doctor Report (schema=v{self.schema_version}, mode={mode_value})")
        for check in self.checks:
            parts = [f"[{check.status.value}]", check.name]
            if check.error_category:
                parts.append(f"category={check.error_category}")
            if check.advice:
                parts.append(f"advice={check.advice}")
            lines.append(" ".join(parts))
        counts = self.summary
        lines.append(
            f"[SUMMARY] PASS={counts['pass']} WARN={counts['warn']} "
            f"FAIL={counts['fail']} SKIPPED={counts['skipped']} EXIT={self.exit_code}"
        )
        return "\n".join(lines)
