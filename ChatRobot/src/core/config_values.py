"""无副作用的配置读取、解析函数与领域配置值对象。

本模块不读取全局配置、不修改进程环境，也不负责热重载或文件写回。
``core.config.Settings`` 负责运行时生命周期，本模块只提供可复用的解析边界。
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from pathlib import Path

from core.identifiers import (
    SessionId,
    UserId,
    normalize_session_id,
    normalize_user_id,
)

logger = logging.getLogger(__name__)


def read_env_file(env_path: Path) -> dict[str, str]:
    """读取 ``.env`` 文件，不改变进程环境。"""
    if not env_path.is_file():
        return {}
    try:
        from dotenv import dotenv_values

        raw = dotenv_values(env_path)
        return {key: (value if value is not None else "") for key, value in raw.items() if key}
    except ImportError:
        pass

    result: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            result[key] = value
    return result


def _split_list(raw: str) -> list[str]:
    normalized = (
        raw.replace("\r", ",")
        .replace("\n", ",")
        .replace("，", ",")
        .replace("、", ",")
        .replace("；", ",")
        .replace(";", ",")
    )
    return [item.strip() for item in normalized.split(",") if item.strip()]


def _parse_group_session_set(raw: str) -> set[SessionId]:
    """解析群聊白名单，兼容纯数字群号与完整命名空间。"""
    result: set[SessionId] = set()
    for item in _split_list(raw):
        if ":" in item or item.isdigit():
            normalized = normalize_session_id(item, is_private=False)
            if normalized:
                result.add(normalized)
        else:
            logger.warning(".env 中群会话项 %r 格式无效，已忽略", item)
    return result


def _parse_ordered_user_ids(raw: str) -> tuple[UserId, ...]:
    """按配置出现顺序解析去重后的用户 ID 元组（供主主人规范标识确定性解析）。"""
    ordered: list[UserId] = []
    seen: set[UserId] = set()
    for item in _split_list(raw):
        if ":" in item or item.isdigit():
            normalized = normalize_user_id(item)
            if normalized and normalized not in seen:
                seen.add(normalized)
                ordered.append(normalized)
        else:
            logger.warning(".env 中用户 ID 项 %r 格式无效，已忽略", item)
    return tuple(ordered)


def _parse_user_id_set(raw: str) -> set[UserId]:
    """解析用户白名单或管理员集合。"""
    return set(_parse_ordered_user_ids(raw))


def _parse_str_list(raw: str, default: list[str]) -> list[str]:
    items = _split_list(raw)
    return items or default


def _parse_bool(raw: str, default: bool = False) -> bool:
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return default
    return cleaned in {"1", "true", "yes", "on"}


def _parse_float_range(
    raw: str,
    fallback: tuple[float, float],
    field_name: str,
) -> tuple[float, float]:
    """解析单个秒数或区间，例如 ``2``、``1.0-3.0``、``1~2.5``。"""
    cleaned = raw.strip()
    if not cleaned:
        return fallback
    normalized = cleaned.replace("~", "-").replace("～", "-")
    if "-" in normalized:
        parts = [part.strip() for part in normalized.split("-", 1)]
        try:
            low = max(0.0, float(parts[0]))
            high = max(0.0, float(parts[1]))
            return (min(low, high), max(low, high))
        except ValueError:
            logger.warning(".env 中 %s=%r 不是有效秒数区间，保留旧值 %s", field_name, raw, fallback)
            return fallback
    try:
        value = max(0.0, float(normalized))
        return (value, value)
    except ValueError:
        logger.warning(".env 中 %s=%r 不是有效秒数，保留旧值 %s", field_name, raw, fallback)
        return fallback


_VALID_THINKING_LEVELS: frozenset[str] = frozenset({"minimal", "low", "medium", "high", "xhigh"})


def _parse_thinking_level(raw: str, fallback: str, field_name: str) -> str:
    """解析 Gemini thinking_level。"""
    value = (raw or "").strip().lower()
    if not value:
        return fallback
    if value in _VALID_THINKING_LEVELS:
        return value
    logger.warning(
        ".env 中 %s=%r 无效（可选 minimal/low/medium/high/xhigh），保留旧值 %s",
        field_name,
        raw,
        fallback,
    )
    return fallback


def _parse_reply_verbosity(raw: str, fallback: str = "auto") -> str:
    value = raw.strip().lower()
    if not value:
        return fallback
    alias_map = {
        "auto": "auto",
        "自动": "auto",
        "自适应": "auto",
        "short": "short",
        "brief": "short",
        "简短": "short",
        "极简": "short",
        "normal": "normal",
        "正常": "normal",
    }
    if value in alias_map:
        return alias_map[value]
    logger.warning(
        ".env 中 REPLY_VERBOSITY=%r 无效（可选 auto/short/normal），保留旧值 %s", raw, fallback
    )
    return fallback


_VALID_QQ_ADAPTER_IMPLS: frozenset[str] = frozenset({"modular"})


def _parse_qq_adapter_impl(raw: str, fallback: str = "modular") -> str:
    """Parse the startup-only QQ adapter implementation switch."""

    value = (raw or "").strip().lower()
    if not value:
        return fallback
    if value in _VALID_QQ_ADAPTER_IMPLS:
        return value
    logger.warning(
        ".env 中 QQ_ADAPTER_IMPL=%r 无效（当前仅支持 modular），回退 %s",
        raw,
        fallback,
    )
    return fallback


_VALID_LLM_PROVIDERS: frozenset[str] = frozenset({"gemini", "openai_compat"})
LLM_FAILOVER_COOLDOWN_SECONDS_DEFAULT: int = 60
LLM_FAILOVER_COOLDOWN_SECONDS_MIN: int = 5
LLM_FAILOVER_COOLDOWN_SECONDS_MAX: int = 3600
LLM_FAILOVER_FAILURE_THRESHOLD_DEFAULT: int = 2
LLM_FAILOVER_FAILURE_THRESHOLD_MIN: int = 1
LLM_FAILOVER_FAILURE_THRESHOLD_MAX: int = 5
LLM_CHAT_TIMEOUT_SECONDS_DEFAULT: float = 60.0
LLM_CHAT_TIMEOUT_SECONDS_MIN: float = 10.0
LLM_CHAT_TIMEOUT_SECONDS_MAX: float = 300.0
LLM_BG_TIMEOUT_SECONDS_DEFAULT: float = 90.0
LLM_BG_TIMEOUT_SECONDS_MIN: float = 15.0
LLM_BG_TIMEOUT_SECONDS_MAX: float = 600.0
NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS_DEFAULT: float = 15.0
NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS_MIN: float = 2.0
NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS_MAX: float = 60.0


def _parse_llm_provider(raw: str, fallback: str) -> str:
    """解析启动时选择的模型网关。"""

    value = (raw or "").strip().lower()
    if not value:
        return fallback
    if value in _VALID_LLM_PROVIDERS:
        return value
    logger.warning(
        ".env 中 LLM_PROVIDER=%r 无效（可选 gemini/openai_compat），回退 %s",
        raw,
        fallback,
    )
    return fallback


def _parse_llm_fallback_provider(raw: str) -> str:
    """严格解析显式备用模型网关（仅允许空值、gemini 或 openai_compat，非法值启动 fail-fast）。"""
    value = (raw or "").strip().lower()
    if not value:
        return ""
    if value in _VALID_LLM_PROVIDERS:
        return value
    raise ValueError(f"LLM_FALLBACK_PROVIDER={raw!r} 无效（仅允许留空、gemini 或 openai_compat）")


def _parse_failover_int(
    raw: str,
    *,
    default: int,
    field_name: str,
    min_val: int,
    max_val: int,
) -> int:
    """严格解析启动期故障切换整型参数，非法或越界时 fail-fast 抛 ValueError。"""
    cleaned = (raw or "").strip()
    if not cleaned:
        return default
    try:
        value = int(cleaned)
    except ValueError as exc:
        raise ValueError(f"{field_name} 必须为整数（允许范围 {min_val}..{max_val}）") from exc
    if value < min_val or value > max_val:
        raise ValueError(f"{field_name} 超出允许范围 {min_val}..{max_val}: {value}")
    return value


def _parse_group_float_map(
    raw: str,
    field_name: str,
    min_val: float = 0.0,
    max_val: float | None = None,
) -> dict[SessionId, float]:
    """解析按群配置的浮点映射。"""
    result: dict[SessionId, float] = {}
    for item in _split_list(raw):
        normalized = item.replace("：", ":")
        if ":" not in normalized:
            logger.warning(".env 中 %s 项 %r 缺少冒号，已忽略", field_name, item)
            continue
        group_id, value_text = normalized.rsplit(":", 1)
        group_id, value_text = group_id.strip(), value_text.strip()
        if not group_id or (":" not in group_id and not group_id.isdigit()):
            logger.warning(".env 中 %s 群标识 %r 无效，已忽略", field_name, group_id)
            continue
        try:
            value = max(min_val, float(value_text))
            if max_val is not None:
                value = min(max_val, value)
            result[normalize_session_id(group_id, is_private=False)] = value
        except ValueError:
            logger.warning(".env 中 %s 数值 %r 无效，已忽略", field_name, value_text)
    return result


def _safe_int(
    raw: str,
    fallback: int,
    field_name: str,
    min_val: int = 1,
    max_val: int | None = None,
) -> int:
    if not raw.strip():
        return fallback
    try:
        value = max(min_val, int(raw.strip()))
        if max_val is not None:
            value = min(max_val, value)
        return value
    except ValueError:
        logger.warning(".env 中 %s=%r 不是有效整数，保留旧值 %d", field_name, raw, fallback)
        return fallback


def _parse_strict_int(
    raw: str,
    fallback: int,
    field_name: str,
    *,
    min_val: int,
    max_val: int,
) -> int:
    """严格校验整数范围；非法或越界时记录脱敏 WARNING 并回退至上一次有效值。"""
    cleaned = raw.strip()
    if not cleaned:
        return fallback
    try:
        value = int(cleaned)
    except ValueError:
        logger.warning(
            ".env 中 %s 不是有效整数（允许范围 %d..%d），回退保留上一次有效值 %d",
            field_name,
            min_val,
            max_val,
            fallback,
        )
        return fallback
    if value < min_val or value > max_val:
        logger.warning(
            ".env 中 %s 超出允许范围（%d..%d），回退保留上一次有效值 %d",
            field_name,
            min_val,
            max_val,
            fallback,
        )
        return fallback
    return value


def _safe_float(
    raw: str,
    fallback: float,
    field_name: str,
    min_val: float = 0.0,
    max_val: float | None = None,
) -> float:
    if not raw.strip():
        return fallback
    try:
        parsed = float(raw.strip())
    except ValueError:
        logger.warning(".env 中 %s=%r 不是有效小数，保留旧值 %s", field_name, raw, fallback)
        return fallback
    if not math.isfinite(parsed):
        logger.warning(".env 中 %s=%r 不是有限小数，保留旧值 %s", field_name, raw, fallback)
        return fallback
    value = max(min_val, parsed)
    if max_val is not None:
        value = min(max_val, value)
    return value


@dataclass(frozen=True)
class PathConfig:
    """运行时路径配置快照。"""

    env_path: Path
    runtime_dir: Path
    knowledge_db_path: Path
    logs_dir: Path
    knowledge_dir: Path
    personas_dir: Path
    instances_dir: Path


@dataclass(frozen=True)
class LLMConfig:
    """模型、温度和推理等级配置快照。"""

    api_key: str
    model: str
    bg_model: str
    reflection_model: str
    summary_model: str
    embedding_model: str
    chat_temperature: float
    bg_temperature: float
    thinking_level: str
    bg_thinking_level: str
    enable_token_ledger: bool
    provider: str
    openai_compat_base_url: str
    openai_compat_model: str
    openai_compat_bg_model: str
    openai_compat_embedding_model: str
    fallback_provider: str = ""
    failover_cooldown_seconds: int = LLM_FAILOVER_COOLDOWN_SECONDS_DEFAULT
    failover_failure_threshold: int = LLM_FAILOVER_FAILURE_THRESHOLD_DEFAULT
    chat_timeout_seconds: float = LLM_CHAT_TIMEOUT_SECONDS_DEFAULT
    bg_timeout_seconds: float = LLM_BG_TIMEOUT_SECONDS_DEFAULT


@dataclass(frozen=True)
class PlatformConfig:
    """平台连接与平台功能开关配置快照。"""

    napcat_ws_url: str
    napcat_access_token: str
    qq_adapter_impl: str
    enable_video_watcher: bool
    enable_bilibili_adapter: bool
    bili_comment_mode: str
    bili_dry_run: bool
    bili_owner_uid: str
    bili_credential_notify_owner: bool
    bili_allowed_video_oids: frozenset[str]
    bili_allowed_user_mids: frozenset[str]
    bili_thread_max_replies: int
    bili_auto_browse_min_duration_seconds: int
    bili_auto_browse_max_duration_seconds: int
    bili_auto_browse_pages: int
    bili_auto_browse_page_size: int
    bili_auto_browse_interest_cooldown_seconds: int
    enable_bili_auto_browse: bool
    bili_auto_browse_interval_hours: float
    bili_auto_browse_startup_grace_seconds: int = 1800
    bili_approval_ttl_seconds: int = 21600
    bili_provocation_threshold: float = 0.6
    napcat_reconnect_max_backoff_seconds: float = NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS_DEFAULT


@dataclass(frozen=True)
class MemoryConfig:
    """记忆、学习与知识维护配置快照。"""

    enable_cross_platform_identity_links: bool
    enable_memory_pull_tools: bool
    enable_owner_memory: bool
    owner_memory_sync_interval: int
    enable_auto_learning_loop: bool
    learning_tick_seconds: float
    enable_interest_evolution: bool
    interest_evolution_interval_messages: int
    qq_interest_weight: float
    enable_daily_reflection: bool
    reflection_trigger_hour: int
    enable_weekly_drift_check: bool
    enable_self_knowledge_maintenance: bool
    self_knowledge_interval_messages: int
    kb_auto_search: bool
    kb_min_score: float
    auto_profile_growth: bool
    profile_growth_interval: int


@dataclass(frozen=True)
class SafetyConfig:
    """上下文、监听窗口和回复风控配置快照。"""

    context_limit: int
    context_mode: str
    context_window_size: int
    context_max_age_hours: float
    context_stale_media_hours: float
    group_cooldown_seconds: float
    at_cooldown_seconds: float
    random_reply_probability: float
    idle_reply_multiplier: float
    owner_reply_multiplier: float
    streak_reply_multiplier: float
    active_chat_window_seconds: float
    max_consecutive_ambient_replies: int
    enable_reply_anti_repeat: bool
    reply_anti_repeat_window: int
    enable_windowed_listening: bool
    direct_listen_window_seconds: float
    random_listen_window_range: tuple[float, float]
    random_listen_roll_cooldown_seconds: float
    listen_max_duty_cycle: float
    dormant_ring_buffer_size: int


@dataclass(frozen=True)
class TelemetryConfig:
    """脱敏运行遥测配置快照。"""

    enable_interaction_telemetry: bool = False
    telemetry_ttl_days: int = 14


TOKEN_BUDGET_DAILY_LIMIT_DEFAULT: int = 100_000
TOKEN_BUDGET_DAILY_LIMIT_MIN: int = 1
TOKEN_BUDGET_DAILY_LIMIT_MAX: int = 1_000_000_000
TOKEN_BUDGET_OWNER_RESERVE_DEFAULT: int = 20_000
TOKEN_BUDGET_OWNER_RESERVE_MIN: int = 0
TOKEN_BUDGET_INPUT_RESERVE_DEFAULT: int = 2_048
TOKEN_BUDGET_INPUT_RESERVE_MIN: int = 0
TOKEN_BUDGET_MAX_CALL_RESERVATION_DEFAULT: int = 8_192
TOKEN_BUDGET_MAX_CALL_RESERVATION_MIN: int = 1
TOKEN_BUDGET_MAX_CALL_RESERVATION_MAX: int = 1_000_000


@dataclass(frozen=True)
class TokenBudgetConfig:
    """独立本地 Token 预算门禁配置快照（支持热重载）。"""

    daily_limit: int = TOKEN_BUDGET_DAILY_LIMIT_DEFAULT
    owner_reserve: int = TOKEN_BUDGET_OWNER_RESERVE_DEFAULT
    input_reserve: int = TOKEN_BUDGET_INPUT_RESERVE_DEFAULT
    max_call_reservation: int = TOKEN_BUDGET_MAX_CALL_RESERVATION_DEFAULT
    config_valid: bool = True


LOCAL_ONNX_THREADS_DEFAULT: int = 2
LOCAL_ONNX_THREADS_MIN: int = 1
LOCAL_ONNX_THREADS_MAX: int = 2
LOCAL_ONNX_MAX_IN_FLIGHT_DEFAULT: int = 4
LOCAL_ONNX_MAX_IN_FLIGHT_MIN: int = 1
LOCAL_ONNX_MAX_IN_FLIGHT_MAX: int = 16
LOCAL_ONNX_TIMEOUT_SECONDS_DEFAULT: float = 3.0
LOCAL_ONNX_TIMEOUT_SECONDS_MIN: float = 0.5
LOCAL_ONNX_TIMEOUT_SECONDS_MAX: float = 15.0
LOCAL_ONNX_IDLE_UNLOAD_SECONDS_DEFAULT: int = 600
LOCAL_ONNX_IDLE_UNLOAD_SECONDS_MIN: int = 60
LOCAL_ONNX_IDLE_UNLOAD_SECONDS_MAX: int = 7200
LOCAL_ONNX_FAILURE_THRESHOLD_DEFAULT: int = 3
LOCAL_ONNX_FAILURE_THRESHOLD_MIN: int = 1
LOCAL_ONNX_FAILURE_THRESHOLD_MAX: int = 10
LOCAL_ONNX_COOLDOWN_SECONDS_DEFAULT: int = 300
LOCAL_ONNX_COOLDOWN_SECONDS_MIN: int = 30
LOCAL_ONNX_COOLDOWN_SECONDS_MAX: int = 3600
LOCAL_EMBEDDING_DEDUP_THRESHOLD_DEFAULT: float = 0.86
LOCAL_EMBEDDING_DEDUP_THRESHOLD_MIN: float = 0.50
LOCAL_EMBEDDING_DEDUP_THRESHOLD_MAX: float = 0.99
LOCAL_EMBEDDING_LORE_MIN_SCORE_DEFAULT: float = 0.72
LOCAL_EMBEDDING_LORE_MIN_SCORE_MIN: float = 0.40
LOCAL_EMBEDDING_LORE_MIN_SCORE_MAX: float = 0.99
LOCAL_OCR_MIN_CONFIDENCE_DEFAULT: float = 0.78
LOCAL_OCR_MIN_CONFIDENCE_MIN: float = 0.30
LOCAL_OCR_MIN_CONFIDENCE_MAX: float = 0.99
LOCAL_OCR_MIN_CHARS_DEFAULT: int = 12
LOCAL_OCR_MIN_CHARS_MIN: int = 4
LOCAL_OCR_MIN_CHARS_MAX: int = 200


@dataclass(frozen=True)
class LocalPerceptionConfig:
    """本地轻量感知两件套（可选 ONNX 插件）只读配置快照。"""

    enable_local_perception: bool = False
    local_models_dir: Path = Path("runtime/models")
    local_onnx_threads: int = LOCAL_ONNX_THREADS_DEFAULT
    local_onnx_max_in_flight: int = LOCAL_ONNX_MAX_IN_FLIGHT_DEFAULT
    local_onnx_timeout_seconds: float = LOCAL_ONNX_TIMEOUT_SECONDS_DEFAULT
    local_onnx_idle_unload_seconds: int = LOCAL_ONNX_IDLE_UNLOAD_SECONDS_DEFAULT
    local_onnx_failure_threshold: int = LOCAL_ONNX_FAILURE_THRESHOLD_DEFAULT
    local_onnx_cooldown_seconds: int = LOCAL_ONNX_COOLDOWN_SECONDS_DEFAULT
    enable_local_embedding: bool = True
    local_embedding_dedup_threshold: float = LOCAL_EMBEDDING_DEDUP_THRESHOLD_DEFAULT
    local_embedding_lore_min_score: float = LOCAL_EMBEDDING_LORE_MIN_SCORE_DEFAULT
    enable_local_ocr: bool = True
    local_ocr_min_confidence: float = LOCAL_OCR_MIN_CONFIDENCE_DEFAULT
    local_ocr_min_chars: int = LOCAL_OCR_MIN_CHARS_DEFAULT
    local_ocr_skip_cloud_vision: bool = True


AFFECT_FLAVORS_HABITUATION_WINDOW_SECONDS_DEFAULT: int = 1200
AFFECT_FLAVORS_HABITUATION_WINDOW_SECONDS_MIN: int = 60
AFFECT_FLAVORS_HABITUATION_WINDOW_SECONDS_MAX: int = 7200
AFFECT_FLAVORS_LOW_CONFIDENCE_THRESHOLD_DEFAULT: float = 0.60
AFFECT_FLAVORS_LOW_CONFIDENCE_THRESHOLD_MIN: float = 0.10
AFFECT_FLAVORS_LOW_CONFIDENCE_THRESHOLD_MAX: float = 0.95
AUTO_WEB_SEARCH_COOLDOWN_SECONDS_DEFAULT: int = 180
AUTO_WEB_SEARCH_COOLDOWN_SECONDS_MIN: int = 30
AUTO_WEB_SEARCH_COOLDOWN_SECONDS_MAX: int = 3600
AUTO_WEB_SEARCH_DAILY_LIMIT_PER_SESSION_DEFAULT: int = 8
AUTO_WEB_SEARCH_DAILY_LIMIT_PER_SESSION_MIN: int = 1
AUTO_WEB_SEARCH_DAILY_LIMIT_PER_SESSION_MAX: int = 50
AUTO_WEB_SEARCH_TIMEOUT_SECONDS_DEFAULT: float = 8.0
AUTO_WEB_SEARCH_TIMEOUT_SECONDS_MIN: float = 2.0
AUTO_WEB_SEARCH_TIMEOUT_SECONDS_MAX: float = 30.0
MEDIA_FETCH_MAX_REDIRECTS_DEFAULT: int = 3
MEDIA_FETCH_MAX_REDIRECTS_MIN: int = 0
MEDIA_FETCH_MAX_REDIRECTS_MAX: int = 5
TOOL_EXECUTION_MAX_CALLS_PER_TURN_DEFAULT: int = 2
TOOL_EXECUTION_MAX_CALLS_PER_TURN_MIN: int = 1
TOOL_EXECUTION_MAX_CALLS_PER_TURN_MAX: int = 5
TOOL_EXECUTION_COOLDOWN_SECONDS_DEFAULT: float = 3.0
TOOL_EXECUTION_COOLDOWN_SECONDS_MIN: float = 0.0
TOOL_EXECUTION_COOLDOWN_SECONDS_MAX: float = 60.0


@dataclass(frozen=True)
class AffectGovernanceConfig:
    """8 维情绪味道层、自适应思考、自动联网搜索与安全治理只读配置快照（均支持热重载）。"""

    enable_affect_flavors: bool = True
    affect_flavors_habituation_window_seconds: int = (
        AFFECT_FLAVORS_HABITUATION_WINDOW_SECONDS_DEFAULT
    )
    affect_flavors_low_confidence_threshold: float = AFFECT_FLAVORS_LOW_CONFIDENCE_THRESHOLD_DEFAULT
    enable_adaptive_thinking: bool = True
    enable_auto_web_search: bool = False
    auto_web_search_cooldown_seconds: int = AUTO_WEB_SEARCH_COOLDOWN_SECONDS_DEFAULT
    auto_web_search_daily_limit_per_session: int = AUTO_WEB_SEARCH_DAILY_LIMIT_PER_SESSION_DEFAULT
    auto_web_search_timeout_seconds: float = AUTO_WEB_SEARCH_TIMEOUT_SECONDS_DEFAULT
    media_fetch_max_redirects: int = MEDIA_FETCH_MAX_REDIRECTS_DEFAULT
    tool_execution_max_calls_per_turn: int = TOOL_EXECUTION_MAX_CALLS_PER_TURN_DEFAULT
    tool_execution_cooldown_seconds: float = TOOL_EXECUTION_COOLDOWN_SECONDS_DEFAULT


DESKTOP_BRIDGE_HOST_DEFAULT: str = "127.0.0.1"
DESKTOP_BRIDGE_ALLOWED_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost"})
DESKTOP_BRIDGE_PORT_DEFAULT: int = 0
DESKTOP_BRIDGE_PORT_MIN: int = 1024
DESKTOP_BRIDGE_PORT_MAX: int = 65535
DESKTOP_TOUCH_COOLDOWN_SECONDS_DEFAULT: int = 20
DESKTOP_TOUCH_COOLDOWN_SECONDS_MIN: int = 5
DESKTOP_TOUCH_COOLDOWN_SECONDS_MAX: int = 600
DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_DEFAULT: float = 1.0
DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_MIN: float = 0.2
DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_MAX: float = 10.0

DESKTOP_BRIDGE_RESTART_KEYS: frozenset[str] = frozenset(
    {
        "ENABLE_DESKTOP_BRIDGE",
        "DESKTOP_BRIDGE_HOST",
        "DESKTOP_BRIDGE_PORT",
    }
)
DESKTOP_BRIDGE_HOT_RELOAD_KEYS: frozenset[str] = frozenset(
    {
        "DESKTOP_TOUCH_COOLDOWN_SECONDS",
        "DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS",
    }
)
TURN_TRACE_MAX_ITEMS_DEFAULT: int = 50
TURN_TRACE_MAX_ITEMS_MIN: int = 10
TURN_TRACE_MAX_ITEMS_MAX: int = 200


def validate_desktop_bridge_host(raw: str) -> str:
    """fail-closed 校验桌面桥接监听地址：仅允许 `127.0.0.1` 或 `localhost`（不区分大小写）。"""
    if not isinstance(raw, str):
        raise ValueError("DESKTOP_BRIDGE_HOST 必须为字符串（仅允许 127.0.0.1 或 localhost）")
    cleaned = raw.strip().lower()
    if not cleaned:
        return DESKTOP_BRIDGE_HOST_DEFAULT
    if cleaned in DESKTOP_BRIDGE_ALLOWED_HOSTS:
        return cleaned
    raise ValueError(
        f"DESKTOP_BRIDGE_HOST={raw!r} 必须为本机回环地址（仅允许 127.0.0.1 或 localhost）"
    )


def parse_desktop_bridge_port(
    raw: str | int,
    *,
    default: int = DESKTOP_BRIDGE_PORT_DEFAULT,
) -> int:
    """fail-closed 校验桌面桥接监听端口：仅允许 `0`（自动分配空闲端口）或 `1024..65535`。"""
    if isinstance(raw, bool):
        raise ValueError("DESKTOP_BRIDGE_PORT 不能为布尔值（仅允许 0 或 1024..65535）")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            value = default
        else:
            try:
                value = int(cleaned)
            except ValueError as exc:
                raise ValueError(
                    f"DESKTOP_BRIDGE_PORT={raw!r} 不是有效整数（仅允许 0 或 1024..65535）"
                ) from exc
    else:
        raise ValueError("DESKTOP_BRIDGE_PORT 必须为整数或数字字符串（仅允许 0 或 1024..65535）")

    if value == 0 or (DESKTOP_BRIDGE_PORT_MIN <= value <= DESKTOP_BRIDGE_PORT_MAX):
        return value
    raise ValueError(
        f"DESKTOP_BRIDGE_PORT={value} 超出允许范围（仅允许 0 或 "
        f"{DESKTOP_BRIDGE_PORT_MIN}..{DESKTOP_BRIDGE_PORT_MAX}）"
    )


@dataclass(frozen=True)
class DesktopBridgeConfig:
    """独立桌面陪伴桥接（仅 127.0.0.1 回环鉴权）不可变配置快照。"""

    enable_desktop_bridge: bool = False
    host: str = DESKTOP_BRIDGE_HOST_DEFAULT
    port: int = DESKTOP_BRIDGE_PORT_DEFAULT
    touch_cooldown_seconds: int = DESKTOP_TOUCH_COOLDOWN_SECONDS_DEFAULT
    state_push_min_interval_seconds: float = DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_DEFAULT

    def __post_init__(self) -> None:
        object.__setattr__(self, "enable_desktop_bridge", bool(self.enable_desktop_bridge))
        object.__setattr__(self, "host", validate_desktop_bridge_host(self.host))
        object.__setattr__(
            self,
            "port",
            parse_desktop_bridge_port(self.port, default=DESKTOP_BRIDGE_PORT_DEFAULT),
        )
        if isinstance(self.touch_cooldown_seconds, bool):
            raise ValueError("DESKTOP_TOUCH_COOLDOWN_SECONDS 不能为布尔值")
        cooldown = int(self.touch_cooldown_seconds)
        if (
            cooldown < DESKTOP_TOUCH_COOLDOWN_SECONDS_MIN
            or cooldown > DESKTOP_TOUCH_COOLDOWN_SECONDS_MAX
        ):
            raise ValueError(
                f"DESKTOP_TOUCH_COOLDOWN_SECONDS 超出允许范围 "
                f"{DESKTOP_TOUCH_COOLDOWN_SECONDS_MIN}..{DESKTOP_TOUCH_COOLDOWN_SECONDS_MAX}: "
                f"{cooldown}"
            )
        object.__setattr__(self, "touch_cooldown_seconds", cooldown)

        if isinstance(self.state_push_min_interval_seconds, bool):
            raise ValueError("DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS 不能为布尔值")
        interval = float(self.state_push_min_interval_seconds)
        if not math.isfinite(interval) or (
            interval < DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_MIN
            or interval > DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_MAX
        ):
            raise ValueError(
                f"DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS 超出允许范围 "
                f"{DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_MIN}.."
                f"{DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_MAX}: {interval}"
            )
        object.__setattr__(self, "state_push_min_interval_seconds", interval)
