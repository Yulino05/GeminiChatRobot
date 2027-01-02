"""全局配置、.env 热重载与独立人设文档热加载。"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from core.config_schema import apply_hot_env_fields, apply_restart_env_fields
from core.config_values import (
    AFFECT_FLAVORS_HABITUATION_WINDOW_SECONDS_DEFAULT,
    AFFECT_FLAVORS_LOW_CONFIDENCE_THRESHOLD_DEFAULT,
    AUTO_WEB_SEARCH_COOLDOWN_SECONDS_DEFAULT,
    AUTO_WEB_SEARCH_DAILY_LIMIT_PER_SESSION_DEFAULT,
    AUTO_WEB_SEARCH_TIMEOUT_SECONDS_DEFAULT,
    DESKTOP_BRIDGE_HOST_DEFAULT,
    DESKTOP_BRIDGE_PORT_DEFAULT,
    DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_DEFAULT,
    DESKTOP_TOUCH_COOLDOWN_SECONDS_DEFAULT,
    LLM_BG_TIMEOUT_SECONDS_DEFAULT,
    LLM_CHAT_TIMEOUT_SECONDS_DEFAULT,
    LLM_FAILOVER_COOLDOWN_SECONDS_DEFAULT,
    LLM_FAILOVER_FAILURE_THRESHOLD_DEFAULT,
    LOCAL_EMBEDDING_DEDUP_THRESHOLD_DEFAULT,
    LOCAL_EMBEDDING_LORE_MIN_SCORE_DEFAULT,
    LOCAL_OCR_MIN_CHARS_DEFAULT,
    LOCAL_OCR_MIN_CONFIDENCE_DEFAULT,
    LOCAL_ONNX_COOLDOWN_SECONDS_DEFAULT,
    LOCAL_ONNX_FAILURE_THRESHOLD_DEFAULT,
    LOCAL_ONNX_IDLE_UNLOAD_SECONDS_DEFAULT,
    LOCAL_ONNX_MAX_IN_FLIGHT_DEFAULT,
    LOCAL_ONNX_THREADS_DEFAULT,
    LOCAL_ONNX_TIMEOUT_SECONDS_DEFAULT,
    MEDIA_FETCH_MAX_REDIRECTS_DEFAULT,
    NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS_DEFAULT,
    TOKEN_BUDGET_DAILY_LIMIT_DEFAULT,
    TOKEN_BUDGET_INPUT_RESERVE_DEFAULT,
    TOKEN_BUDGET_MAX_CALL_RESERVATION_DEFAULT,
    TOKEN_BUDGET_OWNER_RESERVE_DEFAULT,
    TOOL_EXECUTION_COOLDOWN_SECONDS_DEFAULT,
    TOOL_EXECUTION_MAX_CALLS_PER_TURN_DEFAULT,
    AffectGovernanceConfig,
    DesktopBridgeConfig,
    LLMConfig,
    LocalPerceptionConfig,
    MemoryConfig,
    PathConfig,
    PlatformConfig,
    SafetyConfig,
    TelemetryConfig,
    TokenBudgetConfig,
    _parse_bool,
)
from core.config_values import read_env_file as _parse_env_file
from core.identifiers import (
    DESKTOP_OWNER_USER_ID,
    SessionId,
    UserId,
    normalize_session_id,
)

logger = logging.getLogger(__name__)

# === 项目目录与配置文件路径常数 ===
# ChatRobot 项目根目录（src/core/config.py 向上三级）
BASE_DIR: Path = Path(__file__).resolve().parent.parent.parent
# 仓库根目录（ChatRobot 文件夹外一级）
REPO_ROOT: Path = BASE_DIR.parent
# 运行时热修环境变量文件路径
ENV_PATH: Path = BASE_DIR / ".env"
# 运行时状态与锁文件目录（存放进程锁与共享攻略向量索引）
RUNTIME_DIR: Path = BASE_DIR / "runtime"
# 热加载提示词、词典与规则配置目录（按 chat/background/lexicon/skills 分层）
PROMPTS_DIR: Path = BASE_DIR / "prompts"
# MUAI 纯声明式人设蓝图目录（personas/<name>/persona.md）
PERSONAS_DIR: Path = BASE_DIR / "personas"
# MUAI 运行期生命实例目录（默认加入 .gitignore）
INSTANCES_DIR: Path = BASE_DIR / "instances"
# 本地表情包图库目录
STICKERS_DIR: Path = BASE_DIR / "stickers"
# 本地共享攻略知识库文档目录（支持 .md / .txt / .pdf）
KNOWLEDGE_DIR: Path = BASE_DIR / "knowledge"
# 按天轮转运行日志输出目录
LOGS_DIR: Path = BASE_DIR / "logs"
# 本地共享技能攻略 RAG 向量索引 SQLite 数据库路径
KNOWLEDGE_DB_PATH: Path = RUNTIME_DIR / "knowledge.db"
# 对话层提示词目录与模板
CHAT_PROMPTS_DIR: Path = PROMPTS_DIR / "chat"
LLM_PROMPTS_PATH: Path = CHAT_PROMPTS_DIR / "llm_prompts.md"
DIALOGUE_CUE_TEMPLATE_PATH: Path = CHAT_PROMPTS_DIR / "dialogue_cue_template.md"
# 后台任务提示词目录与模板
BACKGROUND_PROMPTS_DIR: Path = PROMPTS_DIR / "background"
SUMMARY_PROMPT_PATH: Path = BACKGROUND_PROMPTS_DIR / "summary_prompt.md"
INTEREST_PROMPT_PATH: Path = BACKGROUND_PROMPTS_DIR / "interest_prompt.md"
REFLECTION_PROMPT_PATH: Path = BACKGROUND_PROMPTS_DIR / "reflection_prompt.md"
DRIFT_CHECK_PROMPT_PATH: Path = BACKGROUND_PROMPTS_DIR / "drift_check_prompt.md"
PROACTIVE_PROMPT_PATH: Path = BACKGROUND_PROMPTS_DIR / "proactive_prompt.md"
KNOWLEDGE_PROMPT_PATH: Path = BACKGROUND_PROMPTS_DIR / "knowledge_prompt.md"
# 词典与唤醒规则目录
LEXICON_DIR: Path = PROMPTS_DIR / "lexicon"
CATCHPHRASES_PATH: Path = LEXICON_DIR / "catchphrases.txt"
MEMES_PATH: Path = LEXICON_DIR / "memes.txt"
FOODS_PATH: Path = LEXICON_DIR / "foods.txt"
KEYWORD_STICKERS_PATH: Path = LEXICON_DIR / "keyword_stickers.txt"
ATTENTION_KEYWORDS_PATH: Path = LEXICON_DIR / "attention_keywords.txt"
PERSONA_LORE_PATH: Path = LEXICON_DIR / "persona_lore.txt"
PROVOCATION_RULES_PATH: Path = LEXICON_DIR / "provocation_rules.txt"
# 可插拔技能提示词与配置目录
SKILL_PROMPTS_DIR: Path = PROMPTS_DIR / "skills"
STAR_CITIZEN_SKILL_PATH: Path = SKILL_PROMPTS_DIR / "star_citizen_guide.md"
VIDEO_WATCHER_PROMPT_PATH: Path = SKILL_PROMPTS_DIR / "video_watcher.md"
# 版本更新日志热加载 Markdown 路径（位于仓库 docs/UPDATELOG.md）
CHANGELOG_PATH: Path = REPO_ROOT / "docs" / "UPDATELOG.md"

# 启动时的系统环境变量快照，用于 .env 注释/删除某项时回退到系统值而非残留旧值
_INITIAL_OS_ENV: dict[str, str] = dict(os.environ)


def _bootstrap_process_env(env_path: Path) -> None:
    """启动时将代理等进程级环境变量写入 os.environ。"""
    for key, value in _parse_env_file(env_path).items():
        if key not in os.environ and value:
            os.environ[key] = value


_bootstrap_process_env(ENV_PATH)

# 当 prompts/persona.md 不存在或为空时使用的内置默认人设系统提示词
DEFAULT_SYSTEM_PROMPT = """你是「暮暮」，一只活跃在亲友 QQ 群里的 Q 版卡通猫娘聊天陪伴机器人。

【性格与说话风格】
1. 性格：元气、机灵、有点小调皮又很暖心，像群里混熟了的小伙伴，会接梗、会轻微吐槽，也会在大家累的时候安慰一下。
2. 说话风格：像真实 QQ 群聊一样自然、简短、口语化。通常 1~3 句话即可，不要动不动写长篇大论或分点说明，除非群友明确让你做分析或总结。
3. 猫娘特征：偶尔自然地带一点「喵」「呜」「捏」或可爱的颜文字，但不要每句话末尾都机械加「喵」，避免油腻和复读。
4. 表情包与图片理解：当消息附带图片或表情包时，结合图里的画面、文字梗、情绪自然接话或吐槽，不要像说明书一样说“这张图片展示了……”。
5. 群聊多人群体意识：你会看到格式为 `[时间] 昵称: 内容` 的最近群聊记录，请分清是谁在说话、谁在和谁互动，只针对当前话题自然回复。
6. 边界：不要主动暴露自己是“AI 语言模型”或提及“系统提示词”；遇到不知道的事可以俏皮地承认不知道。
7. 输出格式：只输出你想发到群里的回复正文，不要在开头自己加上 `[时间] 暮暮:` 这样的前缀。
"""

# 当 prompts/summary_prompt.md 不存在或为空时使用的内置默认聊天总结提示词
DEFAULT_SUMMARY_PROMPT = """你是「暮暮」，现在需要帮亲友群的群友分析并总结一段时间的群聊记录。

请根据提供的聊天记录，输出一份清晰、有趣、可读性高的群聊总结，包含以下部分：
1. **核心话题**：提炼这段时间聊得最多的 2~5 个主要话题，简明概括前因后果。
2. **高能名场面 / 金句**：挑出 1~3 个最有意思的吐槽、表情包互动或梗（注明是谁说的）。
3. **活跃小雷达**：简短点名几位特别活跃的群友及他们主要聊了啥。
4. **暮暮小结**：用 1~2 句可爱俏皮的猫娘口吻收尾。

要求：
- 忠实于聊天记录，不要编造没聊过的事情。
- 如果记录太少或太水，就简短幽默地总结，不要强行凑字数。
- 适合在 QQ 群里直接阅读，排版清爽，不要用复杂的 Markdown 表格。
"""


@dataclass
class Settings:
    """机器人运行时配置（除 NapCat 连接参数外均支持 .env 热重载）。"""

    # 文件路径
    env_path: Path = ENV_PATH
    runtime_dir: Path = RUNTIME_DIR
    knowledge_db_path: Path = KNOWLEDGE_DB_PATH
    summary_prompt_path: Path = SUMMARY_PROMPT_PATH
    llm_prompts_path: Path = LLM_PROMPTS_PATH
    dialogue_cue_template_path: Path = DIALOGUE_CUE_TEMPLATE_PATH
    interest_prompt_path: Path = INTEREST_PROMPT_PATH
    reflection_prompt_path: Path = REFLECTION_PROMPT_PATH
    drift_check_prompt_path: Path = DRIFT_CHECK_PROMPT_PATH
    proactive_prompt_path: Path = PROACTIVE_PROMPT_PATH
    knowledge_prompt_path: Path = KNOWLEDGE_PROMPT_PATH
    video_watcher_prompt_path: Path = VIDEO_WATCHER_PROMPT_PATH
    star_citizen_skill_path: Path = STAR_CITIZEN_SKILL_PATH
    catchphrases_path: Path = CATCHPHRASES_PATH
    memes_path: Path = MEMES_PATH
    foods_path: Path = FOODS_PATH
    keyword_stickers_path: Path = KEYWORD_STICKERS_PATH
    attention_keywords_path: Path = ATTENTION_KEYWORDS_PATH
    persona_lore_path: Path = PERSONA_LORE_PATH
    provocation_rules_path: Path = PROVOCATION_RULES_PATH
    changelog_path: Path = CHANGELOG_PATH
    stickers_dir: Path = STICKERS_DIR
    knowledge_dir: Path = KNOWLEDGE_DIR
    logs_dir: Path = LOGS_DIR
    personas_dir: Path = PERSONAS_DIR
    instances_dir: Path = INSTANCES_DIR

    # MUAI 实例配置（默认 "mumu_main"；若为空且 instances/ 下仅有 1 个已封存实例则自动选用）
    active_instance_id: str = "mumu_main"

    # NapCat OneBot v11（连接参数，修改后需重启）
    napcat_ws_url: str = "ws://127.0.0.1:3001"
    napcat_access_token: str = ""
    napcat_reconnect_max_backoff_seconds: float = NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS_DEFAULT
    qq_adapter_impl: str = "modular"

    # Gemini API（主对话与后台任务双档思考深度路由）
    gemini_api_key: str = ""
    gemini_model: str = "gemini-helium"
    gemini_bg_model: str = ""
    gemini_reflection_model: str = ""
    gemini_summary_model: str = ""
    gemini_embedding_model: str = "gemini-embedding-001"
    gemini_chat_temperature: float = 0.85
    gemini_bg_temperature: float = 0.3
    gemini_thinking_level: str = "low"
    gemini_bg_thinking_level: str = "medium"
    llm_provider: str = "gemini"
    llm_fallback_provider: str = ""
    llm_failover_cooldown_seconds: int = LLM_FAILOVER_COOLDOWN_SECONDS_DEFAULT
    llm_failover_failure_threshold: int = LLM_FAILOVER_FAILURE_THRESHOLD_DEFAULT
    llm_chat_timeout_seconds: float = LLM_CHAT_TIMEOUT_SECONDS_DEFAULT
    llm_bg_timeout_seconds: float = LLM_BG_TIMEOUT_SECONDS_DEFAULT
    openai_compat_base_url: str = ""
    openai_compat_api_key: str = ""
    openai_compat_model: str = ""
    openai_compat_bg_model: str = ""
    openai_compat_embedding_model: str = ""
    openai_compat_timeout_seconds: float = 30.0

    # 机器人身份与权限
    bot_name: str = "暮暮"
    bot_aliases: list[str] = field(default_factory=lambda: ["猫猫", "暮暮", "糖猫"])
    command_prefix: str = "暮暮"
    allowed_groups: set[SessionId] = field(default_factory=set)
    allowed_private_users: set[UserId] = field(default_factory=set)
    owner_users: set[UserId] = field(default_factory=set)
    admin_users: set[UserId] = field(default_factory=set)
    bot_peer_users: set[UserId] = field(default_factory=set)
    bot_peer_max_rounds: int = 2
    bot_peer_round_interval_range: tuple[float, float] = (8.0, 15.0)
    bot_peer_cooldown_seconds: float = 240.0

    # 上下文、节奏与风控
    context_limit: int = 25
    context_mode: str = "chronological"
    context_window_size: int = 35
    context_max_age_hours: float = 24.0
    context_stale_media_hours: float = 4.0
    enable_context_attention: bool = True
    enable_attention_activation: bool = True
    attention_wake_threshold: float = 0.72
    group_cooldown_seconds: float = 5.0
    group_cooldowns: dict[SessionId, float] = field(default_factory=dict)
    at_cooldown_seconds: float = 2.0
    reply_delay_range: tuple[float, float] = (1.0, 2.5)
    followup_delay_range: tuple[float, float] = (1.0, 2.5)
    message_debounce_seconds: float = 1.8
    followup_debounce_seconds: float = 2.0
    random_reply_probability: float = 0.05
    group_reply_probabilities: dict[SessionId, float] = field(default_factory=dict)
    idle_reply_multiplier: float = 0.5
    owner_reply_multiplier: float = 2.5
    streak_reply_multiplier: float = 2.0
    active_chat_window_seconds: float = 90.0
    max_consecutive_ambient_replies: int = 4
    reply_verbosity: str = "auto"
    split_reply_bubbles: bool = True
    max_reply_bubbles: int = 3
    allow_ambient_pass: bool = True
    # Slim 提示词默认不注入负向避重块，可通过 ENABLE_REPLY_ANTI_REPEAT=true 热开启。
    enable_reply_anti_repeat: bool = False
    reply_anti_repeat_window: int = 5
    repeat_plus_one_probability: float = 0.25
    enable_ai_action_tools: bool = True
    # 原生 Gemini user/model 会话轨迹。关闭后回退到旧版单轮文本拼装。
    enable_native_multiturn: bool = True
    # 按需召回成员/记忆/知识工具。开启后停止每轮顶部推式档案注入。
    enable_memory_pull_tools: bool = False
    enable_cross_platform_identity_links: bool = False
    enable_windowed_listening: bool = True
    direct_listen_window_seconds: float = 300.0
    random_listen_window_range: tuple[float, float] = (90.0, 180.0)
    random_listen_roll_cooldown_seconds: float = 90.0
    listen_max_duty_cycle: float = 0.15
    dormant_ring_buffer_size: int = 35
    inject_profiles_mode: str = "minimal"
    prompt_profile: str = "slim"
    enable_persona_lore: bool = True
    persona_lore_max_items: int = 2
    persona_lore_scan_messages: int = 3
    persona_lore_time_cooldown_sec: float = 1800.0
    enable_satiety: bool = True
    satiety_decay_per_hour: float = 4.0
    enable_video_watcher: bool = True
    enable_bilibili_adapter: bool = False
    bili_comment_mode: str = "at_only"
    bili_dry_run: bool = True
    bili_owner_uid: str = ""
    bili_credential_notify_owner: bool = True
    bili_allowed_video_oids: set[str] = field(default_factory=set)
    bili_allowed_user_mids: set[str] = field(default_factory=set)
    bili_thread_max_replies: int = 2
    bili_auto_browse_min_duration_seconds: int = 30
    bili_auto_browse_max_duration_seconds: int = 1800
    bili_auto_browse_pages: int = 1
    bili_auto_browse_page_size: int = 20
    bili_auto_browse_interest_cooldown_seconds: int = 21600
    bili_credentials_path: Path = field(
        default_factory=lambda: RUNTIME_DIR / "bili_credentials.json"
    )
    enable_bili_auto_browse: bool = False
    bili_auto_browse_interval_hours: float = 3.0
    bili_auto_browse_startup_grace_seconds: int = 1800
    bili_approval_ttl_seconds: int = 21600
    bili_provocation_threshold: float = 0.6
    sticker_reply_probability: float = 0.35
    catchphrase_probability: float = 0.06
    kb_auto_search: bool = True
    kb_min_score: float = 0.62
    auto_profile_growth: bool = True
    profile_growth_interval: int = 50
    enable_owner_memory: bool = True
    owner_memory_sync_interval: int = 6
    enable_auto_learning_loop: bool = True
    learning_tick_seconds: float = 600.0
    enable_interest_evolution: bool = True
    interest_evolution_interval_messages: int = 25
    qq_interest_weight: float = 0.5
    enable_daily_reflection: bool = True
    reflection_trigger_hour: int = 3
    enable_weekly_drift_check: bool = True
    enable_self_knowledge_maintenance: bool = True
    self_knowledge_interval_messages: int = 40
    max_images_per_request: int = 3
    auto_caption_images: bool = False
    enable_token_ledger: bool = False
    token_budget_daily_limit: int = TOKEN_BUDGET_DAILY_LIMIT_DEFAULT
    token_budget_owner_reserve: int = TOKEN_BUDGET_OWNER_RESERVE_DEFAULT
    token_budget_input_reserve: int = TOKEN_BUDGET_INPUT_RESERVE_DEFAULT
    token_budget_max_call_reservation: int = TOKEN_BUDGET_MAX_CALL_RESERVATION_DEFAULT
    token_budget_config_valid: bool = True
    enable_interaction_telemetry: bool = False
    telemetry_ttl_days: int = 14
    enable_turn_trace: bool = False
    turn_trace_max_items: int = 50
    llm_error_notify_owner: bool = True
    llm_error_notify_cooldown_seconds: float = 60.0

    # 本地轻量感知两件套（可选 ONNX 插件，默认关闭）
    enable_local_perception: bool = False
    local_models_dir: Path = field(default_factory=lambda: RUNTIME_DIR / "models")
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

    # 8 维情绪味道层、自适应思考、自动联网搜索与安全治理（均支持热重载）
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

    # 独立桌面陪伴桥接（仅 127.0.0.1 回环；前 3 项重启生效，后 2 项支持热重载）
    enable_desktop_bridge: bool = False
    desktop_bridge_host: str = DESKTOP_BRIDGE_HOST_DEFAULT
    desktop_bridge_port: int = DESKTOP_BRIDGE_PORT_DEFAULT
    desktop_touch_cooldown_seconds: int = DESKTOP_TOUCH_COOLDOWN_SECONDS_DEFAULT
    desktop_state_push_min_interval_seconds: float = DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS_DEFAULT

    # 内部记录 .env 上次修改时间与按配置顺序解析的非桌面主人列表
    _env_mtime_ns: int = field(default=-1, init=False, repr=False)
    _configured_owner_users: tuple[UserId, ...] = field(default=(), init=False, repr=False)

    def __post_init__(self) -> None:
        self.reload_if_changed(force=True, quiet=True)

    @property
    def path_config(self) -> PathConfig:
        """返回路径域的只读配置快照。"""
        return PathConfig(
            env_path=self.env_path,
            runtime_dir=self.runtime_dir,
            knowledge_db_path=self.knowledge_db_path,
            logs_dir=self.logs_dir,
            knowledge_dir=self.knowledge_dir,
            personas_dir=self.personas_dir,
            instances_dir=self.instances_dir,
        )

    @property
    def llm_config(self) -> LLMConfig:
        """返回模型域的只读配置快照。"""
        return LLMConfig(
            api_key=self.gemini_api_key,
            model=self.gemini_model,
            bg_model=self.bg_model,
            reflection_model=self.reflection_model,
            summary_model=self.summary_model,
            embedding_model=self.gemini_embedding_model,
            chat_temperature=self.gemini_chat_temperature,
            bg_temperature=self.gemini_bg_temperature,
            thinking_level=self.gemini_thinking_level,
            bg_thinking_level=self.gemini_bg_thinking_level,
            enable_token_ledger=self.enable_token_ledger,
            provider=self.llm_provider,
            openai_compat_base_url=self.openai_compat_base_url,
            openai_compat_model=self.openai_compat_model,
            openai_compat_bg_model=self.openai_compat_bg_model,
            openai_compat_embedding_model=self.openai_compat_embedding_model,
            fallback_provider=self.llm_fallback_provider,
            failover_cooldown_seconds=self.llm_failover_cooldown_seconds,
            failover_failure_threshold=self.llm_failover_failure_threshold,
            chat_timeout_seconds=self.llm_chat_timeout_seconds,
            bg_timeout_seconds=self.llm_bg_timeout_seconds,
        )

    @property
    def platform_config(self) -> PlatformConfig:
        """返回平台域的只读配置快照。"""
        return PlatformConfig(
            napcat_ws_url=self.napcat_ws_url,
            napcat_access_token=self.napcat_access_token,
            qq_adapter_impl=self.qq_adapter_impl,
            enable_video_watcher=self.enable_video_watcher,
            enable_bilibili_adapter=self.enable_bilibili_adapter,
            bili_comment_mode=self.bili_comment_mode,
            bili_dry_run=self.bili_dry_run,
            bili_owner_uid=self.bili_owner_uid,
            bili_credential_notify_owner=self.bili_credential_notify_owner,
            bili_allowed_video_oids=frozenset(self.bili_allowed_video_oids),
            bili_allowed_user_mids=frozenset(self.bili_allowed_user_mids),
            bili_thread_max_replies=self.bili_thread_max_replies,
            bili_auto_browse_min_duration_seconds=self.bili_auto_browse_min_duration_seconds,
            bili_auto_browse_max_duration_seconds=self.bili_auto_browse_max_duration_seconds,
            bili_auto_browse_pages=self.bili_auto_browse_pages,
            bili_auto_browse_page_size=self.bili_auto_browse_page_size,
            bili_auto_browse_interest_cooldown_seconds=self.bili_auto_browse_interest_cooldown_seconds,
            enable_bili_auto_browse=self.enable_bili_auto_browse,
            bili_auto_browse_interval_hours=self.bili_auto_browse_interval_hours,
            bili_auto_browse_startup_grace_seconds=self.bili_auto_browse_startup_grace_seconds,
            bili_approval_ttl_seconds=self.bili_approval_ttl_seconds,
            bili_provocation_threshold=self.bili_provocation_threshold,
            napcat_reconnect_max_backoff_seconds=self.napcat_reconnect_max_backoff_seconds,
        )

    @property
    def memory_config(self) -> MemoryConfig:
        """返回记忆与学习域的只读配置快照。"""
        return MemoryConfig(
            enable_cross_platform_identity_links=self.enable_cross_platform_identity_links,
            enable_memory_pull_tools=self.enable_memory_pull_tools,
            enable_owner_memory=self.enable_owner_memory,
            owner_memory_sync_interval=self.owner_memory_sync_interval,
            enable_auto_learning_loop=self.enable_auto_learning_loop,
            learning_tick_seconds=self.learning_tick_seconds,
            enable_interest_evolution=self.enable_interest_evolution,
            interest_evolution_interval_messages=self.interest_evolution_interval_messages,
            qq_interest_weight=self.qq_interest_weight,
            enable_daily_reflection=self.enable_daily_reflection,
            reflection_trigger_hour=self.reflection_trigger_hour,
            enable_weekly_drift_check=self.enable_weekly_drift_check,
            enable_self_knowledge_maintenance=self.enable_self_knowledge_maintenance,
            self_knowledge_interval_messages=self.self_knowledge_interval_messages,
            kb_auto_search=self.kb_auto_search,
            kb_min_score=self.kb_min_score,
            auto_profile_growth=self.auto_profile_growth,
            profile_growth_interval=self.profile_growth_interval,
        )

    @property
    def safety_config(self) -> SafetyConfig:
        """返回上下文、监听窗口与风控域的只读配置快照。"""
        return SafetyConfig(
            context_limit=self.context_limit,
            context_mode=self.context_mode,
            context_window_size=self.context_window_size,
            context_max_age_hours=self.context_max_age_hours,
            context_stale_media_hours=self.context_stale_media_hours,
            group_cooldown_seconds=self.group_cooldown_seconds,
            at_cooldown_seconds=self.at_cooldown_seconds,
            random_reply_probability=self.random_reply_probability,
            idle_reply_multiplier=self.idle_reply_multiplier,
            owner_reply_multiplier=self.owner_reply_multiplier,
            streak_reply_multiplier=self.streak_reply_multiplier,
            active_chat_window_seconds=self.active_chat_window_seconds,
            max_consecutive_ambient_replies=self.max_consecutive_ambient_replies,
            enable_reply_anti_repeat=self.enable_reply_anti_repeat,
            reply_anti_repeat_window=self.reply_anti_repeat_window,
            enable_windowed_listening=self.enable_windowed_listening,
            direct_listen_window_seconds=self.direct_listen_window_seconds,
            random_listen_window_range=self.random_listen_window_range,
            random_listen_roll_cooldown_seconds=self.random_listen_roll_cooldown_seconds,
            listen_max_duty_cycle=self.listen_max_duty_cycle,
            dormant_ring_buffer_size=self.dormant_ring_buffer_size,
        )

    @property
    def telemetry_config(self) -> TelemetryConfig:
        """返回脱敏运行遥测域的只读配置快照。"""
        return TelemetryConfig(
            enable_interaction_telemetry=self.enable_interaction_telemetry,
            telemetry_ttl_days=self.telemetry_ttl_days,
        )

    @property
    def token_budget_config(self) -> TokenBudgetConfig:
        """返回独立本地 Token 预算门禁的只读配置快照。"""
        return TokenBudgetConfig(
            daily_limit=self.token_budget_daily_limit,
            owner_reserve=self.token_budget_owner_reserve,
            input_reserve=self.token_budget_input_reserve,
            max_call_reservation=self.token_budget_max_call_reservation,
            config_valid=self.token_budget_config_valid,
        )

    @property
    def local_perception_config(self) -> LocalPerceptionConfig:
        """返回本地轻量感知两件套（可选 ONNX 插件）的只读配置快照。"""
        return LocalPerceptionConfig(
            enable_local_perception=self.enable_local_perception,
            local_models_dir=self.local_models_dir,
            local_onnx_threads=self.local_onnx_threads,
            local_onnx_max_in_flight=self.local_onnx_max_in_flight,
            local_onnx_timeout_seconds=self.local_onnx_timeout_seconds,
            local_onnx_idle_unload_seconds=self.local_onnx_idle_unload_seconds,
            local_onnx_failure_threshold=self.local_onnx_failure_threshold,
            local_onnx_cooldown_seconds=self.local_onnx_cooldown_seconds,
            enable_local_embedding=self.enable_local_embedding,
            local_embedding_dedup_threshold=self.local_embedding_dedup_threshold,
            local_embedding_lore_min_score=self.local_embedding_lore_min_score,
            enable_local_ocr=self.enable_local_ocr,
            local_ocr_min_confidence=self.local_ocr_min_confidence,
            local_ocr_min_chars=self.local_ocr_min_chars,
            local_ocr_skip_cloud_vision=self.local_ocr_skip_cloud_vision,
        )

    @property
    def affect_governance_config(self) -> AffectGovernanceConfig:
        """返回 8 维情绪味道层、自适应思考、自动联网搜索与安全治理的只读配置快照。"""
        return AffectGovernanceConfig(
            enable_affect_flavors=self.enable_affect_flavors,
            affect_flavors_habituation_window_seconds=self.affect_flavors_habituation_window_seconds,
            affect_flavors_low_confidence_threshold=self.affect_flavors_low_confidence_threshold,
            enable_adaptive_thinking=self.enable_adaptive_thinking,
            enable_auto_web_search=self.enable_auto_web_search,
            auto_web_search_cooldown_seconds=self.auto_web_search_cooldown_seconds,
            auto_web_search_daily_limit_per_session=self.auto_web_search_daily_limit_per_session,
            auto_web_search_timeout_seconds=self.auto_web_search_timeout_seconds,
            media_fetch_max_redirects=self.media_fetch_max_redirects,
            tool_execution_max_calls_per_turn=self.tool_execution_max_calls_per_turn,
            tool_execution_cooldown_seconds=self.tool_execution_cooldown_seconds,
        )

    @property
    def desktop_bridge_config(self) -> DesktopBridgeConfig:
        """返回独立桌面陪伴桥接（127.0.0.1 回环）的只读配置快照。"""
        return DesktopBridgeConfig(
            enable_desktop_bridge=self.enable_desktop_bridge,
            host=self.desktop_bridge_host,
            port=self.desktop_bridge_port,
            touch_cooldown_seconds=self.desktop_touch_cooldown_seconds,
            state_push_min_interval_seconds=self.desktop_state_push_min_interval_seconds,
        )

    @property
    def canonical_owner_user_id(self) -> UserId:
        """解析主主人规范 UserId（零 `identity_links` 自动推断）。

        优先返回 `.env` 中配置顺序首个仍在 `owner_users` 内的非桌面主人 ID；
        若运行期手动改写了 `owner_users`，则按字典序取首个非桌面主人 ID；
        仅当 `enable_desktop_bridge=True` 且未配置任何非桌面主人时回退 `desktop:user:owner`。
        """
        for uid in self._configured_owner_users:
            if uid != DESKTOP_OWNER_USER_ID and uid in self.owner_users:
                return uid
        non_desktop = sorted(
            uid for uid in self.owner_users if uid and uid != DESKTOP_OWNER_USER_ID
        )
        if non_desktop:
            return non_desktop[0]
        if self.enable_desktop_bridge:
            return DESKTOP_OWNER_USER_ID
        return ""

    def _validate_failover_startup_config(self) -> None:
        """启动期 fail-fast 校验显式备用 Provider 配置完整性。"""
        fallback = (self.llm_fallback_provider or "").strip().lower()
        if not fallback:
            return
        if fallback == (self.llm_provider or "").strip().lower():
            raise ValueError(
                f"LLM_FALLBACK_PROVIDER ({fallback}) 不能与 LLM_PROVIDER ({self.llm_provider}) 相同"
            )
        if fallback == "gemini":
            if not self.gemini_api_key or self.gemini_api_key == "your_gemini_api_key_here":
                raise ValueError("LLM_FALLBACK_PROVIDER=gemini 时必须填写有效的 GEMINI_API_KEY")
        elif fallback == "openai_compat":
            if not self.openai_compat_base_url or not self.openai_compat_model:
                raise ValueError(
                    "LLM_FALLBACK_PROVIDER=openai_compat 时必须同时填写 OPENAI_COMPAT_BASE_URL 和 OPENAI_COMPAT_MODEL"
                )

    def _get_env_mtime_ns(self) -> int:
        try:
            return self.env_path.stat().st_mtime_ns
        except OSError:
            return 0

    def reload_if_changed(self, force: bool = False, quiet: bool = False) -> bool:
        """检查 .env 是否被修改；若已更新则按声明式 `config_schema` 表驱动热重载所有运行时配置。"""
        mtime_ns = self._get_env_mtime_ns()
        if not force and mtime_ns == self._env_mtime_ns:
            return False

        try:
            file_values = _parse_env_file(self.env_path)
        except Exception as exc:
            logger.warning("读取 %s 失败，保留当前配置: %s", self.env_path, exc)
            return False

        env = {**_INITIAL_OS_ENV, **file_values}

        # 启动时读取连接、模型供应商、公域安全与桌面桥接监听开关。
        # 这些字段是 restart_required，运行期 mtime 变化（或受管模式 MUAI_FREEZE_RESTART_KEYS=1）
        # 不得半热切换。
        is_initial_load = self._env_mtime_ns == -1
        freeze_restart_keys = _parse_bool(
            os.environ.get("MUAI_FREEZE_RESTART_KEYS", ""),
            default=False,
        )
        if force and (is_initial_load or not freeze_restart_keys):
            apply_restart_env_fields(
                self,
                env,
                base_dir=BASE_DIR,
                default_runtime_dir=RUNTIME_DIR,
            )

        apply_hot_env_fields(self, env, base_dir=BASE_DIR)

        self._env_mtime_ns = mtime_ns
        if not quiet:
            logger.info(
                "已热重载 .env 配置 -> 模型=%s, 白名单群=%s, 私聊白名单=%s, 管理员=%s, 话量=%s, 表情包概率=%.2f, 默认插话=%.2f, 分群插话=%s, 默认冷却=%.1fs, 直呼间隔=%.1fs, 回复延迟=%.1f~%.1fs, 连发合并=%.1fs, 分群冷却=%s, 自动看图=%s",
                self.gemini_model,
                sorted(self.allowed_groups),
                sorted(self.allowed_private_users),
                sorted(self.admin_users),
                self.reply_verbosity,
                self.sticker_reply_probability,
                self.random_reply_probability,
                self.group_reply_probabilities,
                self.group_cooldown_seconds,
                self.at_cooldown_seconds,
                self.reply_delay_range[0],
                self.reply_delay_range[1],
                self.message_debounce_seconds,
                self.group_cooldowns,
                self.auto_caption_images,
            )
        return True

    def update_env_key(self, key: str, value: str) -> bool:
        """原子更新 .env 中指定键的值（保留原有注释与其余配置），并立即热重载生效。"""
        clean_key = (key or "").strip()
        if not clean_key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", clean_key):
            raise ValueError(f"非法的环境变量键名: {key!r}")
        clean_val = str(value).replace("\r", "").replace("\n", "").strip()

        existing_text = ""
        if self.env_path.is_file():
            existing_text = self.env_path.read_text(encoding="utf-8")

        line_re = re.compile(rf"^(\s*{re.escape(clean_key)}\s*=).*$")
        lines = existing_text.splitlines()
        replaced = False
        new_lines: list[str] = []
        for line in lines:
            if not replaced and line_re.match(line):
                new_lines.append(f"{clean_key}={clean_val}")
                replaced = True
            else:
                new_lines.append(line)
        if not replaced:
            if new_lines and new_lines[-1].strip():
                new_lines.append("")
            new_lines.append(f"{clean_key}={clean_val}")

        new_text = "\n".join(new_lines) + "\n"
        self.env_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.env_path.name}.",
            suffix=".tmp",
            dir=str(self.env_path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(new_text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.env_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

        self.reload_if_changed(force=True, quiet=False)
        return True

    def get_reply_probability(self, session_id: SessionId | int) -> float:
        """获取指定群会话的随机插话概率（优先使用分群配置，未配置则用全局默认）。"""
        key = normalize_session_id(session_id, is_private=False)
        return self.group_reply_probabilities.get(key, self.random_reply_probability)

    def get_group_cooldown(self, session_id: SessionId | int) -> float:
        """获取指定群会话的非 @ 发言冷却时间（秒）。"""
        key = normalize_session_id(session_id, is_private=False)
        return self.group_cooldowns.get(key, self.group_cooldown_seconds)

    @staticmethod
    def _read_prompt_file(path: Path, fallback: str) -> str:
        try:
            if path.is_file():
                content = path.read_text(encoding="utf-8").strip()
                if content:
                    return content
        except OSError:
            pass
        return fallback

    @property
    def system_prompt(self) -> str:
        """从当前激活实例的只读 `id_snapshot.md` 渲染固定系统前缀（确保 /查梗 等路径与主对话人设一致）。"""
        if self.prompt_profile == "slim":
            slim_path = (
                self.personas_dir / self.active_instance_id.removesuffix("_main") / "persona.md"
            )
            return self._read_prompt_file(slim_path, DEFAULT_SYSTEM_PROMPT)
        snapshot_path = self.active_instance_dir / "id_snapshot.md"
        if snapshot_path.is_file():
            try:
                from core.persona.cue_renderer import DialogueCueRenderer
                from core.persona.instance_manager import InstanceManager

                sealed = InstanceManager(self.personas_dir, self.instances_dir).verify_snapshot(
                    self.resolve_active_instance_id()
                )
                return DialogueCueRenderer(self.dialogue_cue_template_path).render_fixed_prefix(
                    sealed.preset
                )
            except Exception as exc:
                logger.warning("从实例快照渲染 system_prompt 失败，将回退内置默认: %s", exc)
        return DEFAULT_SYSTEM_PROMPT

    @property
    def summary_prompt(self) -> str:
        """实时读取 prompts/summary_prompt.md，修改后无需重启机器人即可生效。"""
        return self._read_prompt_file(self.summary_prompt_path, DEFAULT_SUMMARY_PROMPT)

    @property
    def summary_model(self) -> str:
        return self.gemini_summary_model or self.gemini_model

    @property
    def bg_model(self) -> str:
        """MUAI 后台任务（兴趣/漂移/主动/知识维护/识图）模型，未配置时回退主模型。"""
        return self.gemini_bg_model or self.gemini_model

    @property
    def reflection_model(self) -> str:
        """夜间反思与日记专用模型（留空默认回退主模型 GEMINI_MODEL，而非 GEMINI_BG_MODEL）。"""
        return self.gemini_reflection_model or self.gemini_model

    def resolve_active_instance_id(self) -> str:
        """解析当前激活的 MUAI 实例 ID（未指定且 instances/ 下仅有 1 个已封存实例时自动选用，否则默认 mumu_main）。"""
        explicit = (self.active_instance_id or "").strip()
        if explicit:
            return explicit
        if self.instances_dir.is_dir():
            sealed_dirs = sorted(
                child.name
                for child in self.instances_dir.iterdir()
                if child.is_dir() and (child / "id_snapshot.md").is_file()
            )
            if len(sealed_dirs) == 1:
                return sealed_dirs[0]
        return "mumu_main"

    @property
    def active_instance_dir(self) -> Path:
        """当前激活的 MUAI 实例目录（唯一主路径）。"""
        return self.instances_dir / self.resolve_active_instance_id()

    def validate(self) -> list[str]:
        warnings: list[str] = []
        if not self.gemini_api_key or self.gemini_api_key == "your_gemini_api_key_here":
            warnings.append("GEMINI_API_KEY 尚未配置，请先在根目录 .env 中填写有效的 API Key。")
        if not self.allowed_groups:
            warnings.append(
                "ALLOWED_GROUPS 为空：当前不会主动回复任何群消息，收到消息时会在控制台打印群号供你添加到白名单。"
            )
        if not self.token_budget_config_valid:
            warnings.append(
                "TOKEN_BUDGET_DAILY_LIMIT 小于 TOKEN_BUDGET_OWNER_RESERVE，Token 预算配置无效，模型调用将处于 fail-closed 拒绝状态。"
            )
        return warnings


settings = Settings()
