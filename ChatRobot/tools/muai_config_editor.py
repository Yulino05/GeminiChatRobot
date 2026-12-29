"""MUAI Alpha 配置 Schema 与安全 .env 编辑器。

该模块只负责白名单配置的校验、脱敏读取和保注释原子写入，不加载 BotBrain，
不连接业务数据库，也不触发 Config.update_env_key() 的既有调用路径。
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

MASK = "********"


@dataclass(frozen=True)
class ConfigSpec:
    key: str
    value_type: str
    default: str
    sensitive: bool
    restart_required: bool
    allowed: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value_type": self.value_type,
            "default": self.default,
            "sensitive": self.sensitive,
            "restart_required": self.restart_required,
            "allowed": list(self.allowed),
            "minimum": self.minimum,
            "maximum": self.maximum,
        }


ALPHA_CONFIG_SPECS: tuple[ConfigSpec, ...] = (
    ConfigSpec("NAPCAT_WS_URL", "url", "ws://127.0.0.1:3001", False, True),
    ConfigSpec("NAPCAT_ACCESS_TOKEN", "string", "", True, True),
    ConfigSpec("LLM_PROVIDER", "enum", "gemini", False, True, ("gemini", "openai_compat")),
    ConfigSpec("GEMINI_API_KEY", "string", "", True, True),
    ConfigSpec("GEMINI_MODEL", "string", "gemini-helium", False, True),
    ConfigSpec("ENABLE_BILIBILI_ADAPTER", "bool", "false", False, True),
    ConfigSpec("BILI_DRY_RUN", "bool", "true", False, True),
    ConfigSpec("GROUP_COOLDOWN_SECONDS", "float", "5.0", False, False, minimum=0.0),
    ConfigSpec("DIRECT_COOLDOWN_SECONDS", "float", "1.5", False, False, minimum=0.0),
    ConfigSpec("MESSAGE_DEBOUNCE_SECONDS", "float", "1.8", False, False, minimum=0.0, maximum=15.0),
    ConfigSpec("ENABLE_SATIETY", "bool", "true", False, False),
    ConfigSpec("SATIETY_DECAY_PER_HOUR", "float", "8.0", False, False, minimum=0.0, maximum=50.0),
    ConfigSpec(
        "DIRECT_LISTEN_WINDOW_SECONDS", "float", "300", False, False, minimum=10.0, maximum=3600.0
    ),
    ConfigSpec("ENABLE_INTERACTION_TELEMETRY", "bool", "false", False, False),
    ConfigSpec("TELEMETRY_TTL_DAYS", "int", "14", False, False, minimum=1.0, maximum=90.0),
)

_SPECS = {spec.key: spec for spec in ALPHA_CONFIG_SPECS}
_KEY_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")


class ConfigValidationError(ValueError):
    """配置键或值不符合 Alpha Schema。"""


def _read_assignments(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _KEY_RE.match(line)
        if not match:
            continue
        key = match.group(1)
        raw = line[match.end() :].strip()
        if len(raw) >= 2 and raw[0] == raw[-1] == '"':
            raw = raw[1:-1]
        values[key] = raw
    return values


def _validate_url(value: str) -> None:
    parsed = urlparse(value)
    if parsed.scheme not in {"ws", "wss"} or not parsed.hostname:
        raise ConfigValidationError("NAPCAT_WS_URL 必须是带非空主机名的 ws:// 或 wss:// 地址")


def _validate_value(spec: ConfigSpec, value: str) -> str:
    cleaned = str(value).replace("\r", "").replace("\n", "").strip()
    if spec.value_type == "url":
        _validate_url(cleaned)
    elif spec.value_type == "enum":
        if cleaned not in spec.allowed:
            raise ConfigValidationError(f"{spec.key} 只能是 {', '.join(spec.allowed)}")
    elif spec.value_type == "bool":
        if cleaned.lower() not in {"true", "false", "1", "0", "yes", "no", "on", "off"}:
            raise ConfigValidationError(f"{spec.key} 不是有效布尔值")
    elif spec.value_type in {"int", "float"}:
        try:
            number = float(cleaned)
        except ValueError as exc:
            raise ConfigValidationError(f"{spec.key} 不是有效数字") from exc
        if spec.value_type == "int" and number != int(number):
            raise ConfigValidationError(f"{spec.key} 必须是整数")
        if spec.minimum is not None and number < spec.minimum:
            raise ConfigValidationError(f"{spec.key} 不能小于 {spec.minimum}")
        if spec.maximum is not None and number > spec.maximum:
            raise ConfigValidationError(f"{spec.key} 不能大于 {spec.maximum}")
    if not cleaned and spec.key == "NAPCAT_WS_URL":
        raise ConfigValidationError("NAPCAT_WS_URL 不能为空")
    return cleaned


class ConfigEditor:
    def __init__(self, env_path: Path) -> None:
        self.env_path = Path(env_path)

    @property
    def specs(self) -> tuple[ConfigSpec, ...]:
        return ALPHA_CONFIG_SPECS

    def schema(self) -> list[dict[str, Any]]:
        return [spec.as_dict() for spec in ALPHA_CONFIG_SPECS]

    def get(self) -> dict[str, dict[str, Any]]:
        values = _read_assignments(self.env_path)
        result: dict[str, dict[str, Any]] = {}
        for spec in ALPHA_CONFIG_SPECS:
            value = values.get(spec.key, spec.default)
            if spec.sensitive:
                result[spec.key] = {
                    "is_sensitive": True,
                    "has_value": bool(value),
                    "masked": MASK if value else "",
                    "restart_required": spec.restart_required,
                }
            else:
                result[spec.key] = {
                    "value": value,
                    "is_sensitive": False,
                    "restart_required": spec.restart_required,
                }
        return result

    def validate(self, updates: dict[str, str]) -> dict[str, str]:
        validated: dict[str, str] = {}
        for key, value in updates.items():
            spec = _SPECS.get(key)
            if spec is None:
                raise ConfigValidationError(f"未注册配置键：{key}")
            if spec.sensitive and value == MASK:
                continue
            validated[key] = _validate_value(spec, value)
        return validated

    def update(self, updates: dict[str, str]) -> dict[str, Any]:
        validated = self.validate(updates)
        if not validated:
            return {"updated": [], "restart_required": False}
        original = self.env_path.read_text(encoding="utf-8") if self.env_path.is_file() else ""
        self.env_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path = self.env_path.with_name(self.env_path.name + ".bak")
        if self.env_path.is_file():
            shutil.copy2(self.env_path, backup_path)
        lines = original.splitlines()
        seen: set[str] = set()
        output: list[str] = []
        for line in lines:
            match = _KEY_RE.match(line)
            key = match.group(1) if match else None
            if key in validated and key not in seen:
                output.append(f"{key}={validated[key]}")
                seen.add(key)
            else:
                output.append(line)
        for key, value in validated.items():
            if key not in seen:
                if output and output[-1].strip():
                    output.append("")
                output.append(f"{key}={value}")
        new_text = "\n".join(output) + "\n"
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{self.env_path.name}.", suffix=".tmp", dir=self.env_path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(new_text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.env_path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        return {
            "updated": list(validated),
            "restart_required": any(_SPECS[key].restart_required for key in validated),
        }
