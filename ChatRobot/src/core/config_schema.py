"""声明式 `.env` 配置 Schema（唯一键名、解析规则、取值范围与热重载真相源）。

职责与边界：
- 仅依赖标准库、`core.config_values`、`core.identifiers` 与 `core.path_policy`；
- 严禁硬编码具体模型版本号字面量（由 `core.config.Settings` 默认值提供）；
- 供 `Settings.reload_if_changed()` 表驱动执行与 `.env.example` 双向一致守卫复用。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core import config_values as cv
from core.identifiers import DESKTOP_OWNER_USER_ID
from core.path_policy import normalize_path

logger = logging.getLogger("core.config")


@dataclass(frozen=True)
class EnvField:
    """单条 `.env` 配置键声明。"""

    env_key: str
    attr: str
    kind: str
    hot_reload: bool = True
    default: Any = None
    min_val: int | float | None = None
    max_val: int | float | None = None
    choices: tuple[str, ...] = ()
    clamp_fallback: bool = False


def _b(key: str, attr: str, default: bool, *, hot: bool = True) -> EnvField:
    return EnvField(key, attr, "bool", hot, default)


def _i(
    key: str,
    attr: str,
    min_v: int = 1,
    max_v: int | None = None,
    *,
    clamp: bool = False,
    kind: str = "int",
    default: Any = None,
    hot: bool = True,
) -> EnvField:
    return EnvField(key, attr, kind, hot, default, min_v, max_v, clamp_fallback=clamp)


def _f(
    key: str,
    attr: str,
    min_v: float = 0.0,
    max_v: float | None = None,
    *,
    clamp: bool = False,
    hot: bool = True,
) -> EnvField:
    return EnvField(key, attr, "float", hot, None, min_v, max_v, clamp_fallback=clamp)


def _s(key: str, attr: str, kind: str, default: Any = None, *, hot: bool = True) -> EnvField:
    return EnvField(key, attr, kind, hot, default)


def _e(
    key: str,
    attr: str,
    choices: tuple[str, ...],
    *,
    default: str | None = None,
) -> EnvField:
    kind = "enum_default" if default is not None else "enum_keep_cur"
    return EnvField(key, attr, kind, True, default, choices=choices)


# === 1. 启动期字段（仅 force 且未冻结 restart_required 时生效） ===
RESTART_ENV_FIELDS: tuple[EnvField, ...] = (
    _s("NAPCAT_WS_URL", "napcat_ws_url", "str_nonempty", "ws://127.0.0.1:3001", hot=False),
    _s("NAPCAT_ACCESS_TOKEN", "napcat_access_token", "str_strip", "", hot=False),
    _f(
        "NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS",
        "napcat_reconnect_max_backoff_seconds",
        cv.NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS_MIN,
        cv.NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS_MAX,
        clamp=True,
        hot=False,
    ),
    _s("QQ_ADAPTER_IMPL", "qq_adapter_impl", "qq_adapter_impl", "modular", hot=False),
    _s("LLM_PROVIDER", "llm_provider", "llm_provider", "gemini", hot=False),
    _s("LLM_FALLBACK_PROVIDER", "llm_fallback_provider", "llm_fallback_provider", hot=False),
    _i(
        "LLM_FAILOVER_COOLDOWN_SECONDS",
        "llm_failover_cooldown_seconds",
        cv.LLM_FAILOVER_COOLDOWN_SECONDS_MIN,
        cv.LLM_FAILOVER_COOLDOWN_SECONDS_MAX,
        kind="failover_int",
        default=cv.LLM_FAILOVER_COOLDOWN_SECONDS_DEFAULT,
        hot=False,
    ),
    _i(
        "LLM_FAILOVER_FAILURE_THRESHOLD",
        "llm_failover_failure_threshold",
        cv.LLM_FAILOVER_FAILURE_THRESHOLD_MIN,
        cv.LLM_FAILOVER_FAILURE_THRESHOLD_MAX,
        kind="failover_int",
        default=cv.LLM_FAILOVER_FAILURE_THRESHOLD_DEFAULT,
        hot=False,
    ),
    _s("OPENAI_COMPAT_BASE_URL", "openai_compat_base_url", "str_strip", "", hot=False),
    _s("OPENAI_COMPAT_API_KEY", "openai_compat_api_key", "str_strip", "", hot=False),
    _s("OPENAI_COMPAT_MODEL", "openai_compat_model", "str_keep_cur", hot=False),
    _s(
        "OPENAI_COMPAT_EMBEDDING_MODEL",
        "openai_compat_embedding_model",
        "str_strip",
        "",
        hot=False,
    ),
    _s("GEMINI_API_KEY", "gemini_api_key", "str_strip", "", hot=False),
    _s("GEMINI_MODEL", "gemini_model", "str_nonempty_class_default", hot=False),
)

RESTART_POST_FAILOVER_ENV_FIELDS: tuple[EnvField, ...] = (
    _b("ENABLE_BILIBILI_ADAPTER", "enable_bilibili_adapter", False, hot=False),
    _b("BILI_DRY_RUN", "bili_dry_run", True, hot=False),
    _s("LOCAL_MODELS_DIR", "local_models_dir", "hook", hot=False),
    _s("ENABLE_DESKTOP_BRIDGE", "enable_desktop_bridge", "bool_keep_cur", hot=False),
    _s("DESKTOP_BRIDGE_HOST", "desktop_bridge_host", "desktop_host", hot=False),
    _s("DESKTOP_BRIDGE_PORT", "desktop_bridge_port", "desktop_port", hot=False),
)

# === 2. 可安全热重载字段 ===
HOT_ENV_FIELDS: tuple[EnvField, ...] = (
    _s("ACTIVE_INSTANCE_ID", "active_instance_id", "str_keep_cur_or", "mumu_main"),
    _s("GEMINI_BG_MODEL", "gemini_bg_model", "str_strip", ""),
    _s("GEMINI_REFLECTION_MODEL", "gemini_reflection_model", "str_strip", ""),
    _s("GEMINI_SUMMARY_MODEL", "gemini_summary_model", "str_strip", ""),
    _s("GEMINI_EMBEDDING_MODEL", "gemini_embedding_model", "str_nonempty_class_default"),
    _f("GEMINI_CHAT_TEMPERATURE", "gemini_chat_temperature", 0.0, 2.0),
    _f("GEMINI_BG_TEMPERATURE", "gemini_bg_temperature", 0.0, 2.0),
    _s("GEMINI_THINKING_LEVEL", "gemini_thinking_level", "thinking_level"),
    _s("GEMINI_BG_THINKING_LEVEL", "gemini_bg_thinking_level", "thinking_level"),
    _s("OPENAI_COMPAT_MODEL", "openai_compat_model", "str_keep_cur"),
    _s("OPENAI_COMPAT_BG_MODEL", "openai_compat_bg_model", "str_keep_cur"),
    _f(
        "LLM_CHAT_TIMEOUT_SECONDS",
        "llm_chat_timeout_seconds",
        cv.LLM_CHAT_TIMEOUT_SECONDS_MIN,
        cv.LLM_CHAT_TIMEOUT_SECONDS_MAX,
        clamp=True,
    ),
    _f(
        "LLM_BG_TIMEOUT_SECONDS",
        "llm_bg_timeout_seconds",
        cv.LLM_BG_TIMEOUT_SECONDS_MIN,
        cv.LLM_BG_TIMEOUT_SECONDS_MAX,
        clamp=True,
    ),
    _s("BOT_NAME", "bot_name", "str_nonempty", "暮暮"),
    _s("BOT_ALIASES", "bot_aliases", "str_list", ("猫猫", "暮暮", "糖猫")),
    _s("COMMAND_PREFIX", "command_prefix", "str_default_allow_empty", "暮暮"),
    _s("ALLOWED_GROUPS", "allowed_groups", "group_set"),
    _s("ALLOWED_PRIVATE_USERS", "allowed_private_users", "hook"),
    _s("OWNER_QQ", "owner_users", "hook"),
    _s("ADMIN_USERS", "admin_users", "hook"),
    _s("BOT_PEER_USERS", "bot_peer_users", "user_set"),
    _i("BOT_PEER_MAX_ROUNDS", "bot_peer_max_rounds", 0),
    _s("BOT_PEER_ROUND_INTERVAL_SECONDS", "bot_peer_round_interval_range", "float_range"),
    _f("BOT_PEER_COOLDOWN_SECONDS", "bot_peer_cooldown_seconds", 0.0, 3600.0),
    _i("CONTEXT_LIMIT", "context_limit", 1),
    _e("CONTEXT_MODE", "context_mode", ("chronological",), default="chronological"),
    _i("CONTEXT_WINDOW_SIZE", "context_window_size", 1),
    _f("CONTEXT_STALE_MEDIA_HOURS", "context_stale_media_hours", 0.0),
    _f("CONTEXT_MAX_AGE_HOURS", "context_max_age_hours", 0.0),
    _b("ENABLE_CONTEXT_ATTENTION", "enable_context_attention", True),
    _b("ENABLE_ATTENTION_ACTIVATION", "enable_attention_activation", True),
    _f("ATTENTION_WAKE_THRESHOLD", "attention_wake_threshold", 0.3, 1.0),
    _f("GROUP_COOLDOWN_SECONDS", "group_cooldown_seconds", 0.0),
    _f("DIRECT_COOLDOWN_SECONDS", "at_cooldown_seconds", 0.0),
    _s("REPLY_DELAY_SECONDS", "reply_delay_range", "float_range"),
    _s("FOLLOWUP_DELAY_SECONDS", "followup_delay_range", "float_range"),
    _f("MESSAGE_DEBOUNCE_SECONDS", "message_debounce_seconds", 0.0, 15.0),
    _f("FOLLOWUP_DEBOUNCE_SECONDS", "followup_debounce_seconds", 0.0, 15.0),
    EnvField("GROUP_COOLDOWNS", "group_cooldowns", "group_float_map", True, min_val=0.0),
    _f("RANDOM_REPLY_PROBABILITY", "random_reply_probability", 0.0, 1.0),
    EnvField(
        "GROUP_REPLY_PROBABILITIES",
        "group_reply_probabilities",
        "group_float_map",
        True,
        min_val=0.0,
        max_val=1.0,
    ),
    _f("IDLE_REPLY_MULTIPLIER", "idle_reply_multiplier", 0.0, 2.0),
    _f("OWNER_REPLY_MULTIPLIER", "owner_reply_multiplier", 0.5, 10.0),
    _f("STREAK_REPLY_MULTIPLIER", "streak_reply_multiplier", 0.5, 10.0),
    _f("ACTIVE_CHAT_WINDOW_SECONDS", "active_chat_window_seconds", 10.0, 600.0),
    _i("MAX_CONSECUTIVE_AMBIENT_REPLIES", "max_consecutive_ambient_replies", 1),
    _s("REPLY_VERBOSITY", "reply_verbosity", "reply_verbosity"),
    _b("SPLIT_REPLY_BUBBLES", "split_reply_bubbles", True),
    _i("MAX_REPLY_BUBBLES", "max_reply_bubbles", 1, 5, clamp=True),
    _b("ALLOW_AMBIENT_PASS", "allow_ambient_pass", True),
    _b("ENABLE_REPLY_ANTI_REPEAT", "enable_reply_anti_repeat", False),
    _i("REPLY_ANTI_REPEAT_WINDOW", "reply_anti_repeat_window", 2, 12, clamp=True),
    _f("REPEAT_PLUS_ONE_PROBABILITY", "repeat_plus_one_probability", 0.0, 1.0),
    _b("ENABLE_AI_ACTION_TOOLS", "enable_ai_action_tools", True),
    _b("ENABLE_NATIVE_MULTITURN", "enable_native_multiturn", True),
    _b("ENABLE_MEMORY_PULL_TOOLS", "enable_memory_pull_tools", False),
    _b("ENABLE_CROSS_PLATFORM_IDENTITY_LINKS", "enable_cross_platform_identity_links", False),
    _b("ENABLE_WINDOWED_LISTENING", "enable_windowed_listening", True),
    _f("DIRECT_LISTEN_WINDOW_SECONDS", "direct_listen_window_seconds", 10.0, 3600.0),
    _s("RANDOM_LISTEN_WINDOW_SECONDS", "random_listen_window_range", "float_range"),
    _f("RANDOM_LISTEN_ROLL_COOLDOWN_SECONDS", "random_listen_roll_cooldown_seconds", 0.0, 3600.0),
    _f("LISTEN_MAX_DUTY_CYCLE", "listen_max_duty_cycle", 0.0, 0.95),
    _i("DORMANT_RING_BUFFER_SIZE", "dormant_ring_buffer_size", 0),
    _e("INJECT_PROFILES_MODE", "inject_profiles_mode", ("minimal", "full", "off")),
    _e("PROMPT_PROFILE", "prompt_profile", ("slim", "full")),
    _b("ENABLE_PERSONA_LORE", "enable_persona_lore", True),
    _i("PERSONA_LORE_MAX_ITEMS", "persona_lore_max_items", 0),
    _i("PERSONA_LORE_SCAN_MESSAGES", "persona_lore_scan_messages", 0),
    _f("PERSONA_LORE_TIME_COOLDOWN_SEC", "persona_lore_time_cooldown_sec", 0.0),
    _b("ENABLE_SATIETY", "enable_satiety", True),
    _f("SATIETY_DECAY_PER_HOUR", "satiety_decay_per_hour", 0.0, 50.0),
    _b("ENABLE_VIDEO_WATCHER", "enable_video_watcher", True),
    _e("BILI_COMMENT_MODE", "bili_comment_mode", ("at_only", "reply_and_at"), default="at_only"),
    _s("BILI_OWNER_UID", "bili_owner_uid", "str_strip", ""),
    _b("BILI_CREDENTIAL_NOTIFY_OWNER", "bili_credential_notify_owner", True),
    _s("BILI_ALLOWED_VIDEO_OIDS", "bili_allowed_video_oids", "str_set"),
    _s("BILI_ALLOWED_USER_MIDS", "bili_allowed_user_mids", "str_set"),
    _i("BILI_THREAD_MAX_REPLIES", "bili_thread_max_replies", 1, 20, clamp=True),
    _i("BILI_AUTO_BROWSE_MIN_DURATION_SECONDS", "bili_auto_browse_min_duration_seconds", 0),
    _i("BILI_AUTO_BROWSE_MAX_DURATION_SECONDS", "bili_auto_browse_max_duration_seconds", 1),
    _i("BILI_AUTO_BROWSE_PAGES", "bili_auto_browse_pages", 1, 10, clamp=True),
    _i("BILI_AUTO_BROWSE_PAGE_SIZE", "bili_auto_browse_page_size", 1, 20, clamp=True),
    _i(
        "BILI_AUTO_BROWSE_INTEREST_COOLDOWN_SECONDS",
        "bili_auto_browse_interest_cooldown_seconds",
        60,
    ),
    _s("BILI_CREDENTIALS_PATH", "bili_credentials_path", "hook"),
    _b("ENABLE_BILI_AUTO_BROWSE", "enable_bili_auto_browse", False),
    _f("BILI_AUTO_BROWSE_INTERVAL_HOURS", "bili_auto_browse_interval_hours", 0.5, 48.0),
    _i(
        "BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS",
        "bili_auto_browse_startup_grace_seconds",
        0,
        86400,
        clamp=True,
    ),
    _i("BILI_APPROVAL_TTL_SECONDS", "bili_approval_ttl_seconds", 600, 172800, clamp=True),
    _f("BILI_PROVOCATION_THRESHOLD", "bili_provocation_threshold", 0.1, 1.0),
    _f("STICKER_REPLY_PROBABILITY", "sticker_reply_probability", 0.0, 1.0),
    _f("CATCHPHRASE_PROBABILITY", "catchphrase_probability", 0.0, 1.0),
    _b("KB_AUTO_SEARCH", "kb_auto_search", True),
    _f("KB_MIN_SCORE", "kb_min_score", 0.0, 1.0),
    _b("AUTO_PROFILE_GROWTH", "auto_profile_growth", True),
    _i("PROFILE_GROWTH_INTERVAL", "profile_growth_interval", 15),
    _b("ENABLE_OWNER_MEMORY", "enable_owner_memory", True),
    _i("OWNER_MEMORY_SYNC_INTERVAL", "owner_memory_sync_interval", 2),
    _b("ENABLE_AUTO_LEARNING_LOOP", "enable_auto_learning_loop", True),
    _f("LEARNING_TICK_SECONDS", "learning_tick_seconds", 60.0, 86400.0),
    _b("ENABLE_INTEREST_EVOLUTION", "enable_interest_evolution", True),
    _i("INTEREST_EVOLUTION_INTERVAL_MESSAGES", "interest_evolution_interval_messages", 5),
    _f("QQ_INTEREST_WEIGHT", "qq_interest_weight", 0.0, 2.0),
    _b("ENABLE_DAILY_REFLECTION", "enable_daily_reflection", True),
    _i("REFLECTION_TRIGGER_HOUR", "reflection_trigger_hour", 0, 23, clamp=True),
    _b("ENABLE_WEEKLY_DRIFT_CHECK", "enable_weekly_drift_check", True),
    _b("ENABLE_SELF_KNOWLEDGE_MAINTENANCE", "enable_self_knowledge_maintenance", True),
    _i("SELF_KNOWLEDGE_INTERVAL_MESSAGES", "self_knowledge_interval_messages", 10),
    _b("AUTO_CAPTION_IMAGES", "auto_caption_images", False),
    _b("ENABLE_TOKEN_LEDGER", "enable_token_ledger", False),
    _i(
        "TOKEN_BUDGET_DAILY_LIMIT",
        "token_budget_daily_limit",
        cv.TOKEN_BUDGET_DAILY_LIMIT_MIN,
        cv.TOKEN_BUDGET_DAILY_LIMIT_MAX,
        kind="strict_int",
    ),
    _i(
        "TOKEN_BUDGET_OWNER_RESERVE",
        "token_budget_owner_reserve",
        cv.TOKEN_BUDGET_OWNER_RESERVE_MIN,
        cv.TOKEN_BUDGET_DAILY_LIMIT_MAX,
        kind="strict_int",
    ),
    _i(
        "TOKEN_BUDGET_MAX_CALL_RESERVATION",
        "token_budget_max_call_reservation",
        cv.TOKEN_BUDGET_MAX_CALL_RESERVATION_MIN,
        cv.TOKEN_BUDGET_MAX_CALL_RESERVATION_MAX,
        kind="strict_int",
    ),
    _s("TOKEN_BUDGET_INPUT_RESERVE", "token_budget_input_reserve", "hook"),
    _b("ENABLE_INTERACTION_TELEMETRY", "enable_interaction_telemetry", False),
    _i("TELEMETRY_TTL_DAYS", "telemetry_ttl_days", 1, 90),
    _b("ENABLE_TURN_TRACE", "enable_turn_trace", False),
    _i(
        "TURN_TRACE_MAX_ITEMS",
        "turn_trace_max_items",
        cv.TURN_TRACE_MAX_ITEMS_MIN,
        cv.TURN_TRACE_MAX_ITEMS_MAX,
        clamp=True,
    ),
    _b("LLM_ERROR_NOTIFY_OWNER", "llm_error_notify_owner", True),
    _f("LLM_ERROR_NOTIFY_COOLDOWN_SECONDS", "llm_error_notify_cooldown_seconds", 0.0, 3600.0),
    _b("ENABLE_LOCAL_PERCEPTION", "enable_local_perception", False),
    _i(
        "LOCAL_ONNX_THREADS",
        "local_onnx_threads",
        cv.LOCAL_ONNX_THREADS_MIN,
        cv.LOCAL_ONNX_THREADS_MAX,
        clamp=True,
    ),
    _i(
        "LOCAL_ONNX_MAX_IN_FLIGHT",
        "local_onnx_max_in_flight",
        cv.LOCAL_ONNX_MAX_IN_FLIGHT_MIN,
        cv.LOCAL_ONNX_MAX_IN_FLIGHT_MAX,
    ),
    _f(
        "LOCAL_ONNX_TIMEOUT_SECONDS",
        "local_onnx_timeout_seconds",
        cv.LOCAL_ONNX_TIMEOUT_SECONDS_MIN,
        cv.LOCAL_ONNX_TIMEOUT_SECONDS_MAX,
    ),
    _i(
        "LOCAL_ONNX_IDLE_UNLOAD_SECONDS",
        "local_onnx_idle_unload_seconds",
        cv.LOCAL_ONNX_IDLE_UNLOAD_SECONDS_MIN,
        cv.LOCAL_ONNX_IDLE_UNLOAD_SECONDS_MAX,
    ),
    _i(
        "LOCAL_ONNX_FAILURE_THRESHOLD",
        "local_onnx_failure_threshold",
        cv.LOCAL_ONNX_FAILURE_THRESHOLD_MIN,
        cv.LOCAL_ONNX_FAILURE_THRESHOLD_MAX,
    ),
    _i(
        "LOCAL_ONNX_COOLDOWN_SECONDS",
        "local_onnx_cooldown_seconds",
        cv.LOCAL_ONNX_COOLDOWN_SECONDS_MIN,
        cv.LOCAL_ONNX_COOLDOWN_SECONDS_MAX,
    ),
    _b("ENABLE_LOCAL_EMBEDDING", "enable_local_embedding", True),
    _f(
        "LOCAL_EMBEDDING_DEDUP_THRESHOLD",
        "local_embedding_dedup_threshold",
        cv.LOCAL_EMBEDDING_DEDUP_THRESHOLD_MIN,
        cv.LOCAL_EMBEDDING_DEDUP_THRESHOLD_MAX,
    ),
    _f(
        "LOCAL_EMBEDDING_LORE_MIN_SCORE",
        "local_embedding_lore_min_score",
        cv.LOCAL_EMBEDDING_LORE_MIN_SCORE_MIN,
        cv.LOCAL_EMBEDDING_LORE_MIN_SCORE_MAX,
    ),
    _b("ENABLE_LOCAL_OCR", "enable_local_ocr", True),
    _f(
        "LOCAL_OCR_MIN_CONFIDENCE",
        "local_ocr_min_confidence",
        cv.LOCAL_OCR_MIN_CONFIDENCE_MIN,
        cv.LOCAL_OCR_MIN_CONFIDENCE_MAX,
    ),
    _i(
        "LOCAL_OCR_MIN_CHARS",
        "local_ocr_min_chars",
        cv.LOCAL_OCR_MIN_CHARS_MIN,
        cv.LOCAL_OCR_MIN_CHARS_MAX,
    ),
    _b("LOCAL_OCR_SKIP_CLOUD_VISION", "local_ocr_skip_cloud_vision", True),
    _b("ENABLE_AFFECT_FLAVORS", "enable_affect_flavors", True),
    _i(
        "AFFECT_FLAVORS_HABITUATION_WINDOW_SECONDS",
        "affect_flavors_habituation_window_seconds",
        cv.AFFECT_FLAVORS_HABITUATION_WINDOW_SECONDS_MIN,
        cv.AFFECT_FLAVORS_HABITUATION_WINDOW_SECONDS_MAX,
        clamp=True,
    ),
    _f(
        "AFFECT_FLAVORS_LOW_CONFIDENCE_THRESHOLD",
        "affect_flavors_low_confidence_threshold",
        cv.AFFECT_FLAVORS_LOW_CONFIDENCE_THRESHOLD_MIN,
        cv.AFFECT_FLAVORS_LOW_CONFIDENCE_THRESHOLD_MAX,
        clamp=True,
    ),
    _b("ENABLE_ADAPTIVE_THINKING", "enable_adaptive_thinking", True),
    _b("ENABLE_AUTO_WEB_SEARCH", "enable_auto_web_search", False),
    _i(
        "AUTO_WEB_SEARCH_COOLDOWN_SECONDS",
        "auto_web_search_cooldown_seconds",
        cv.AUTO_WEB_SEARCH_COOLDOWN_SECONDS_MIN,
        cv.AUTO_WEB_SEARCH_COOLDOWN_SECONDS_MAX,
        clamp=True,
    ),
    _i(
        "AUTO_WEB_SEARCH_DAILY_LIMIT_PER_SESSION",
        "auto_web_search_daily_limit_per_session",
        cv.AUTO_WEB_SEARCH_DAILY_LIMIT_PER_SESSION_MIN,
        cv.AUTO_WEB_SEARCH_DAILY_LIMIT_PER_SESSION_MAX,
        clamp=True,
    ),
    _f(
        "AUTO_WEB_SEARCH_TIMEOUT_SECONDS",
        "auto_web_search_timeout_seconds",
        cv.AUTO_WEB_SEARCH_TIMEOUT_SECONDS_MIN,
        cv.AUTO_WEB_SEARCH_TIMEOUT_SECONDS_MAX,
        clamp=True,
    ),
    _i(
        "MEDIA_FETCH_MAX_REDIRECTS",
        "media_fetch_max_redirects",
        cv.MEDIA_FETCH_MAX_REDIRECTS_MIN,
        cv.MEDIA_FETCH_MAX_REDIRECTS_MAX,
        clamp=True,
    ),
    _i(
        "TOOL_EXECUTION_MAX_CALLS_PER_TURN",
        "tool_execution_max_calls_per_turn",
        cv.TOOL_EXECUTION_MAX_CALLS_PER_TURN_MIN,
        cv.TOOL_EXECUTION_MAX_CALLS_PER_TURN_MAX,
        clamp=True,
    ),
    _f(
        "TOOL_EXECUTION_COOLDOWN_SECONDS",
        "tool_execution_cooldown_seconds",
        cv.TOOL_EXECUTION_COOLDOWN_SECONDS_MIN,
        cv.TOOL_EXECUTION_COOLDOWN_SECONDS_MAX,
        clamp=True,
    ),
    _i(
        "DESKTOP_TOUCH_COOLDOWN_SECONDS",
        "desktop_touch_cooldown_seconds",
        cv.DESKTOP_TOUCH_COOLDOWN_SECONDS_MIN,
        cv.DESKTOP_TOUCH_COOLDOWN_SECONDS_MAX,
        clamp=True,
    ),
    _f(
        "DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS",
        "desktop_state_push_min_interval_seconds",
        cv.DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_MIN,
        cv.DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_MAX,
        clamp=True,
    ),
)

ALL_ENV_KEYS: frozenset[str] = frozenset(
    spec.env_key
    for spec in (*RESTART_ENV_FIELDS, *RESTART_POST_FAILOVER_ENV_FIELDS, *HOT_ENV_FIELDS)
)


def _clamp_int(val: int, min_val: int | None, max_val: int | None) -> int:
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val


def _clamp_float(val: float, min_val: float | None, max_val: float | None) -> float:
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val


def _parse_numeric_field(spec: EnvField, cur: Any, raw: str) -> Any:
    key = spec.env_key
    if spec.kind == "int":
        min_i = int(spec.min_val) if spec.min_val is not None else 1
        max_i = int(spec.max_val) if spec.max_val is not None else None
        fb_i = _clamp_int(int(cur), min_i, max_i) if spec.clamp_fallback else int(cur)
        return cv._safe_int(raw, fallback=fb_i, field_name=key, min_val=min_i, max_val=max_i)
    if spec.kind == "strict_int":
        min_i = int(spec.min_val) if spec.min_val is not None else 0
        max_i = int(spec.max_val) if spec.max_val is not None else 1_000_000_000
        return cv._parse_strict_int(
            raw, fallback=int(cur), field_name=key, min_val=min_i, max_val=max_i
        )
    if spec.kind == "failover_int":
        min_i = int(spec.min_val) if spec.min_val is not None else 1
        max_i = int(spec.max_val) if spec.max_val is not None else 3600
        cur_checked = cv._parse_failover_int(
            str(cur), default=int(spec.default), field_name=key, min_val=min_i, max_val=max_i
        )
        return cv._parse_failover_int(
            raw, default=cur_checked, field_name=key, min_val=min_i, max_val=max_i
        )
    if spec.kind == "float":
        min_f = float(spec.min_val) if spec.min_val is not None else 0.0
        max_f = float(spec.max_val) if spec.max_val is not None else None
        fb_f = _clamp_float(float(cur), min_f, max_f) if spec.clamp_fallback else float(cur)
        return cv._safe_float(raw, fallback=fb_f, field_name=key, min_val=min_f, max_val=max_f)
    if spec.kind == "float_range":
        return cv._parse_float_range(raw, fallback=cur, field_name=key)
    min_f = float(spec.min_val) if spec.min_val is not None else 0.0
    max_f = float(spec.max_val) if spec.max_val is not None else None
    return cv._parse_group_float_map(raw, field_name=key, min_val=min_f, max_val=max_f)


def _apply_env_field(settings: Any, spec: EnvField, env: Mapping[str, str]) -> None:
    if spec.kind == "hook":
        return
    key, cur, raw = spec.env_key, getattr(settings, spec.attr), env.get(spec.env_key, "")
    if spec.kind in {
        "int",
        "strict_int",
        "failover_int",
        "float",
        "float_range",
        "group_float_map",
    }:
        val = _parse_numeric_field(spec, cur, raw)
    elif spec.kind in {"str_strip", "str_default_allow_empty"}:
        val = env.get(key, str(spec.default or "")).strip()
    elif spec.kind == "str_nonempty":
        default_str = str(spec.default or "")
        val = env.get(key, default_str).strip() or default_str
    elif spec.kind == "str_nonempty_class_default":
        default_str = str(getattr(type(settings), spec.attr))
        val = env.get(key, default_str).strip() or default_str
    elif spec.kind == "str_keep_cur":
        val = env.get(key, str(cur)).strip()
    elif spec.kind == "str_keep_cur_or":
        val = env.get(key, str(cur or spec.default or "")).strip()
    elif spec.kind == "str_list":
        default_items = list(spec.default or ())
        val = cv._parse_str_list(env.get(key, ",".join(default_items)), default_items)
    elif spec.kind == "str_set":
        val = set(cv._split_list(raw))
    elif spec.kind == "group_set":
        val = cv._parse_group_session_set(raw)
    elif spec.kind == "user_set":
        val = cv._parse_user_id_set(raw)
    elif spec.kind == "bool":
        val = cv._parse_bool(raw, default=bool(spec.default))
    elif spec.kind == "bool_keep_cur":
        val = cv._parse_bool(raw, default=bool(cur))
    elif spec.kind == "thinking_level":
        val = cv._parse_thinking_level(raw, fallback=str(cur), field_name=key)
    elif spec.kind == "reply_verbosity":
        val = cv._parse_reply_verbosity(raw, fallback=str(cur))
    elif spec.kind == "qq_adapter_impl":
        val = cv._parse_qq_adapter_impl(raw, fallback=str(spec.default or "modular"))
    elif spec.kind == "llm_provider":
        val = cv._parse_llm_provider(raw, fallback=str(spec.default or "gemini"))
    elif spec.kind == "llm_fallback_provider":
        val = cv._parse_llm_fallback_provider(raw if raw.strip() else str(cur))
    elif spec.kind == "enum_default":
        default_str = str(spec.default or "")
        cand = env.get(key, str(cur) if key == "CONTEXT_MODE" else default_str).strip().lower()
        val = cand if cand in spec.choices else default_str
    elif spec.kind == "enum_keep_cur":
        cand = env.get(key, str(cur)).strip().lower()
        val = cand if cand in spec.choices else cur
    elif spec.kind == "desktop_host":
        val = cv.validate_desktop_bridge_host(raw if raw.strip() else str(cur))
    elif spec.kind == "desktop_port":
        val = cv.parse_desktop_bridge_port(
            raw if raw.strip() else cur, default=cv.DESKTOP_BRIDGE_PORT_DEFAULT
        )
    else:
        raise ValueError(f"未知 EnvField kind: {spec.kind!r}")
    setattr(settings, spec.attr, val)


def apply_restart_env_fields(
    settings: Any,
    env: Mapping[str, str],
    *,
    base_dir: Path,
    default_runtime_dir: Path,
) -> None:
    """应用启动期 restart_required 字段与启动期跨字段校验钩子。"""
    for spec in RESTART_ENV_FIELDS:
        _apply_env_field(settings, spec, env)
    settings._validate_failover_startup_config()
    for spec in RESTART_POST_FAILOVER_ENV_FIELDS:
        _apply_env_field(settings, spec, env)

    raw_local_models_dir = env.get("LOCAL_MODELS_DIR", "").strip()
    if raw_local_models_dir:
        settings.local_models_dir = normalize_path(raw_local_models_dir, base_dir=base_dir)
    elif settings.local_models_dir == default_runtime_dir / "models":
        settings.local_models_dir = normalize_path(settings.runtime_dir / "models")
    else:
        settings.local_models_dir = normalize_path(settings.local_models_dir, base_dir=base_dir)


def apply_hot_env_fields(
    settings: Any,
    env: Mapping[str, str],
    *,
    base_dir: Path,
) -> None:
    """应用热重载字段与跨字段一致性钩子。"""
    for spec in HOT_ENV_FIELDS:
        _apply_env_field(settings, spec, env)

    settings.allowed_private_users = cv._parse_user_id_set(env.get("ALLOWED_PRIVATE_USERS", ""))
    raw_configured_owners = cv._parse_ordered_user_ids(env.get("OWNER_QQ", ""))
    settings._configured_owner_users = tuple(
        uid for uid in raw_configured_owners if uid != DESKTOP_OWNER_USER_ID
    )
    settings.owner_users = set(settings._configured_owner_users)
    raw_admins = cv._parse_user_id_set(env.get("ADMIN_USERS", ""))
    if settings.enable_desktop_bridge:
        settings.owner_users.add(DESKTOP_OWNER_USER_ID)
        settings.allowed_private_users.add(DESKTOP_OWNER_USER_ID)
    else:
        settings.owner_users.discard(DESKTOP_OWNER_USER_ID)
        settings.allowed_private_users.discard(DESKTOP_OWNER_USER_ID)
        raw_admins.discard(DESKTOP_OWNER_USER_ID)
    settings.admin_users = raw_admins | settings.owner_users

    if settings.enable_memory_pull_tools:
        settings.inject_profiles_mode = "off"

    if (
        settings.bili_auto_browse_max_duration_seconds
        < settings.bili_auto_browse_min_duration_seconds
    ):
        settings.bili_auto_browse_max_duration_seconds = (
            settings.bili_auto_browse_min_duration_seconds
        )
    raw_cred_path = env.get("BILI_CREDENTIALS_PATH", "").strip()
    if raw_cred_path:
        settings.bili_credentials_path = normalize_path(raw_cred_path, base_dir=base_dir)
    else:
        settings.bili_credentials_path = normalize_path(
            settings.runtime_dir / "bili_credentials.json"
        )

    input_reserve_fallback = min(
        settings.token_budget_input_reserve,
        settings.token_budget_max_call_reservation,
    )
    raw_input_reserve = env.get("TOKEN_BUDGET_INPUT_RESERVE", "")
    if (
        not raw_input_reserve.strip()
        and settings.token_budget_input_reserve > settings.token_budget_max_call_reservation
    ):
        logger.warning(
            ".env 中 TOKEN_BUDGET_INPUT_RESERVE 超过当前 TOKEN_BUDGET_MAX_CALL_RESERVATION，已下调至 %d",
            input_reserve_fallback,
        )
    settings.token_budget_input_reserve = cv._parse_strict_int(
        raw_input_reserve,
        fallback=input_reserve_fallback,
        field_name="TOKEN_BUDGET_INPUT_RESERVE",
        min_val=cv.TOKEN_BUDGET_INPUT_RESERVE_MIN,
        max_val=settings.token_budget_max_call_reservation,
    )
    if settings.token_budget_daily_limit < settings.token_budget_owner_reserve:
        settings.token_budget_config_valid = False
        logger.warning(
            "TOKEN_BUDGET_DAILY_LIMIT (%d) 小于 TOKEN_BUDGET_OWNER_RESERVE (%d)，Token 预算配置已标记为无效并将 fail-closed 拒绝模型调用",
            settings.token_budget_daily_limit,
            settings.token_budget_owner_reserve,
        )
    else:
        settings.token_budget_config_valid = True


__all__ = [
    "ALL_ENV_KEYS",
    "HOT_ENV_FIELDS",
    "RESTART_ENV_FIELDS",
    "RESTART_POST_FAILOVER_ENV_FIELDS",
    "EnvField",
    "apply_hot_env_fields",
    "apply_restart_env_fields",
]
