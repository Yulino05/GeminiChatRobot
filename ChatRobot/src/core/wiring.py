"""核心大脑组合根装配模块（互动工具、领域技能与全量组件图装配）。

职责与边界：
- 提供 `SkillWiringDeps`、`ActionWiringDeps` 与默认注册表装配工厂；
- 提供 `BrainComponents` 与 `build_brain_components(...)` 统一装配 `BotBrain` 依赖组件图，
  让 `BotBrain.__init__` 保持极薄生命周期骨架（≤ 80 行）；
- 严禁导入 `core.brain`、`adapters/`、`integrations/` 或 `tools/`，保持 `core/` 单向依赖边界。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from actions import (
    ActionRegistry,
    FeedBotAction,
    KeywordStickerAction,
    MemoryRecallAction,
    RepeatPlusOneAction,
)
from core.auto_web_search import AutoWebSearchCoordinator
from core.brain_runtime import BrainRuntime
from core.changelog_tool import ChangelogManager
from core.cognition import ExpressionPlanner
from core.commands import CommandHandler
from core.config import Settings
from core.content_assets import (
    CatchphraseManager,
    FoodLexiconManager,
    MemeManager,
    PersonaLoreManager,
    StickerManager,
    StickerOcrCache,
)
from core.context_attention import AttentionKeywordManager, ContextAttentionEngine
from core.desktop_service import DesktopBridgeService
from core.execution_guard import ExecutionGuard
from core.identifiers import ExternalMessageId, SessionId
from core.knowledge import KnowledgeBase, KnowledgeMaintainer
from core.learning_scheduler import LearningScheduler
from core.listening_window import GroupListeningWindowManager
from core.llm import ModelGateway
from core.memory import MemoryApprovalService, MemoryStore, PrivacyMembrane
from core.owner_memory import OwnerMemoryService
from core.pacing import (
    BotPeerBreaker,
    DynamicInterjectionTracker,
    GroupCooldown,
    MessageDebouncer,
)
from core.perception import LocalPerceptionManager
from core.persona import (
    DialogueCueRenderer,
    InstanceManager,
    InterestService,
    LifecycleScheduler,
    ReflectionService,
    SealedSnapshot,
    StateEngine,
)
from core.pipeline import PendingMessageItem, PipelineDeps, ReplyPipeline, TurnTraceRecorder
from core.profile_growth import ProfileGrowthService
from core.runtime_context import RuntimeContext
from core.simulation import GlobalAttentionTracker
from core.telemetry import TelemetryWriter
from core.trigger_policy import TriggerPolicy
from skills import SkillRegistry, StarCitizenGuideSkill, VideoWatcherSkill
from skills.video_watcher.protocols import VideoSourceClient

LocalEmbedCallback = Callable[..., Awaitable[Sequence[Sequence[float]] | None]]
LocalEmbeddingSignatureSpec = str | Callable[[], str]

_MAX_BURST_ITEMS: int = 5
_HTTP_TIMEOUT_SECONDS: float = 15.0


class InstanceNotReadyError(RuntimeError):
    """目标 MUAI 实例尚未封存或迁移，禁止静默退回旧库或空库。"""


@dataclass(frozen=True)
class SkillWiringDeps:
    """装配默认 `SkillRegistry` 所需的只读核心依赖集合。"""

    cfg: Settings
    llm: ModelGateway
    memory: MemoryStore
    stickers: StickerManager
    video_source_client: VideoSourceClient | None = None
    local_embed_fn: LocalEmbedCallback | None = None
    local_embedding_signature: LocalEmbeddingSignatureSpec | None = None


@dataclass(frozen=True)
class ActionWiringDeps:
    """装配默认 `ActionRegistry` 所需的只读核心依赖集合。"""

    cfg: Settings
    memory: MemoryStore
    stickers: StickerManager
    foods: FoodLexiconManager
    knowledge: KnowledgeBase | None = None
    knowledge_maintainer: KnowledgeMaintainer | None = None


SkillRegistryFactory = Callable[[SkillWiringDeps], SkillRegistry]
ActionRegistryFactory = Callable[[ActionWiringDeps], ActionRegistry]


@dataclass(frozen=True)
class BrainWiringCallbacks:
    """组合根装配 `BotBrain` 协作者所需的显式回调集合（避免组合根反向导入 `core.brain`）。"""

    host: Any
    make_bg_structured_caller: Callable[..., Any]
    feed_bot_callback: Callable[[str, SessionId], dict[str, Any]]
    on_config_reloaded: Callable[[], None]
    trigger_bili_browse: Callable[[], Awaitable[Any]]
    notify_owners_text: Callable[[str], Awaitable[bool]]
    notify_owners_on_llm_error: Callable[[Any], Awaitable[bool]]
    noop_send_text: Callable[..., Awaitable[ExternalMessageId | None]]
    on_reply_increment: Callable[[], None]
    spawn_task: Callable[[Any], Any]
    maybe_comment_on_bili_browse: Callable[[Any], Awaitable[Any]]
    on_debouncer_flush: Callable[[SessionId, list[PendingMessageItem]], Awaitable[None]]
    video_watcher_getter: Callable[[], VideoWatcherSkill | None]


@dataclass(frozen=True)
class BrainComponents:
    """组合根一次性产出的 `BotBrain` 核心组件集合。"""

    active_instance_id: str
    instance_manager: InstanceManager
    sealed_snapshot: SealedSnapshot
    instance_dir: Path
    memory: MemoryStore
    runtime_ctx: RuntimeContext
    privacy_membrane: PrivacyMembrane
    llm: ModelGateway
    dialogue_renderer: DialogueCueRenderer
    fixed_system_prefix: str
    state_engine: StateEngine
    interest_service: InterestService
    reflection_service: ReflectionService
    lifecycle_scheduler: LifecycleScheduler
    knowledge_maintainer: KnowledgeMaintainer
    cooldown: GroupCooldown
    interjection: DynamicInterjectionTracker
    peer_breaker: BotPeerBreaker
    listening_window: GroupListeningWindowManager
    attention: ContextAttentionEngine
    attention_keywords: AttentionKeywordManager
    stickers: StickerManager
    sticker_ocr_cache: StickerOcrCache
    local_perception: LocalPerceptionManager
    foods: FoodLexiconManager
    persona_lore: PersonaLoreManager
    catchphrases: CatchphraseManager
    memes: MemeManager
    changelog: ChangelogManager
    http_client: httpx.AsyncClient
    telemetry_writer: TelemetryWriter
    turn_trace_recorder: TurnTraceRecorder
    skills: SkillRegistry
    sc_guide_skill: StarCitizenGuideSkill | None
    video_watcher_skill: VideoWatcherSkill | None
    actions: ActionRegistry
    execution_guard: ExecutionGuard
    auto_web_search: AutoWebSearchCoordinator
    expression_planner: ExpressionPlanner
    reply_pipeline: ReplyPipeline
    debouncer: MessageDebouncer[PendingMessageItem]
    global_attention: GlobalAttentionTracker
    learning_scheduler: LearningScheduler
    trigger_policy: TriggerPolicy
    memory_approval_service: MemoryApprovalService
    desktop_service: DesktopBridgeService
    growth: ProfileGrowthService
    owner_memory: OwnerMemoryService
    commands: CommandHandler


def build_default_skill_registry(
    *,
    cfg: Settings,
    llm: ModelGateway,
    memory: MemoryStore,
    stickers: StickerManager,
    video_source_client: VideoSourceClient | None = None,
    local_embed_fn: LocalEmbedCallback | None = None,
    local_embedding_signature: LocalEmbeddingSignatureSpec | None = None,
) -> SkillRegistry:
    """按默认策略装配跨平台领域技能注册表（攻略 RAG + 公开视频阅读）。"""
    registry = SkillRegistry()
    registry.register(
        StarCitizenGuideSkill(
            cfg=cfg,
            llm=llm,
            memory=memory,
            stickers=stickers,
            local_embed_fn=local_embed_fn,
            local_embedding_signature=local_embedding_signature,
        )
    )
    registry.register(
        VideoWatcherSkill(
            cfg=cfg,
            llm=llm,
            memory=memory,
            client=video_source_client,
        )
    )
    return registry


def build_default_action_registry(
    *,
    cfg: Settings,
    memory: MemoryStore,
    stickers: StickerManager,
    foods: FoodLexiconManager,
    knowledge: KnowledgeBase | None = None,
    knowledge_maintainer: KnowledgeMaintainer | None = None,
) -> ActionRegistry:
    """按默认策略装配跨平台互动工具注册表（关键词贴纸、投喂、+1 复读与按需记忆召回）。"""
    registry = ActionRegistry()
    registry.register(
        KeywordStickerAction(
            rules_path=cfg.keyword_stickers_path,
            stickers=stickers,
        )
    )
    if cfg.enable_satiety:
        registry.register(
            FeedBotAction(
                foods=foods,
                stickers=stickers,
                is_enabled=lambda: cfg.enable_satiety,
            )
        )
    registry.register(RepeatPlusOneAction())
    registry.register(
        MemoryRecallAction(
            memory=memory,
            knowledge=knowledge,
            knowledge_maintainer=knowledge_maintainer,
            owner_user_ids=cfg.owner_users,
            is_enabled=lambda: cfg.enable_memory_pull_tools,
        )
    )
    return registry


def default_skill_registry_factory(deps: SkillWiringDeps) -> SkillRegistry:
    """组合根默认技能工厂：从 `SkillWiringDeps` 构建默认 `SkillRegistry`。"""
    return build_default_skill_registry(
        cfg=deps.cfg,
        llm=deps.llm,
        memory=deps.memory,
        stickers=deps.stickers,
        video_source_client=deps.video_source_client,
        local_embed_fn=deps.local_embed_fn,
        local_embedding_signature=deps.local_embedding_signature,
    )


def default_action_registry_factory(deps: ActionWiringDeps) -> ActionRegistry:
    """组合根默认互动工具工厂：从 `ActionWiringDeps` 构建默认 `ActionRegistry`。"""
    return build_default_action_registry(
        cfg=deps.cfg,
        memory=deps.memory,
        stickers=deps.stickers,
        foods=deps.foods,
        knowledge=deps.knowledge,
        knowledge_maintainer=deps.knowledge_maintainer,
    )


def _seal_and_build_base_engines(cfg: Settings) -> dict[str, Any]:
    active_instance_id = cfg.resolve_active_instance_id()
    instance_manager = InstanceManager(cfg.personas_dir, cfg.instances_dir)
    snapshot_path = cfg.instances_dir / active_instance_id / "id_snapshot.md"
    if not snapshot_path.is_file():
        raise InstanceNotReadyError(
            f"MUAI 实例 `{active_instance_id}` 尚未封存（缺少 {snapshot_path}）。\n"
            "请先通过 InstanceManager.seal() 从 personas/ 封存实例后再启动。"
        )
    sealed_snapshot = instance_manager.verify_snapshot(active_instance_id)
    instance_dir = sealed_snapshot.instance_dir
    memory = MemoryStore(instance_dir / "memory.db")
    runtime_ctx = RuntimeContext(
        runtime=BrainRuntime(),
        scheduler_state_repo=memory.scheduler_state,
    )
    runtime_ctx.restore_from_store()
    llm = ModelGateway(cfg, budget_store=memory.token_budget)
    dialogue_renderer = DialogueCueRenderer(cfg.dialogue_cue_template_path)
    fixed_system_prefix = (
        cfg.system_prompt
        if cfg.prompt_profile == "slim"
        else dialogue_renderer.render_fixed_prefix(sealed_snapshot.preset)
    )
    state_engine = StateEngine(
        memory.db,
        knobs=sealed_snapshot.preset.knobs,
        cue_overrides=sealed_snapshot.preset.cue_overrides,
        enable_satiety=cfg.enable_satiety,
        satiety_decay_per_hour=cfg.satiety_decay_per_hour,
    )
    changelog = ChangelogManager(cfg.changelog_path)
    return {
        "active_instance_id": active_instance_id,
        "instance_manager": instance_manager,
        "sealed_snapshot": sealed_snapshot,
        "instance_dir": instance_dir,
        "memory": memory,
        "runtime_ctx": runtime_ctx,
        "privacy_membrane": PrivacyMembrane(memory),
        "llm": llm,
        "dialogue_renderer": dialogue_renderer,
        "fixed_system_prefix": fixed_system_prefix,
        "state_engine": state_engine,
        "knowledge_maintainer": KnowledgeMaintainer(
            instance_dir,
            cfg.knowledge_prompt_path,
            persona_name=sealed_snapshot.preset.display_name,
        ),
        "cooldown": GroupCooldown(
            normal_seconds=cfg.group_cooldown_seconds,
            at_seconds=cfg.at_cooldown_seconds,
            per_group_seconds=cfg.group_cooldowns,
        ),
        "interjection": DynamicInterjectionTracker(),
        "peer_breaker": BotPeerBreaker(),
        "listening_window": GroupListeningWindowManager(
            direct_window_seconds=cfg.direct_listen_window_seconds,
            random_window_range=cfg.random_listen_window_range,
            roll_cooldown_seconds=cfg.random_listen_roll_cooldown_seconds,
            max_duty_cycle=cfg.listen_max_duty_cycle,
            ring_buffer_size=cfg.dormant_ring_buffer_size,
        ),
        "attention": ContextAttentionEngine(),
        "attention_keywords": AttentionKeywordManager(cfg.attention_keywords_path),
        "stickers": StickerManager(cfg.stickers_dir),
        "sticker_ocr_cache": StickerOcrCache(cfg.runtime_dir / "cache" / "sticker_ocr_index.json"),
        "local_perception": LocalPerceptionManager(cfg),
        "foods": FoodLexiconManager(cfg.foods_path),
        "persona_lore": PersonaLoreManager(cfg.persona_lore_path),
        "catchphrases": CatchphraseManager(cfg.catchphrases_path),
        "memes": MemeManager(cfg.memes_path),
        "changelog": changelog,
        "http_client": httpx.AsyncClient(
            headers={"User-Agent": f"JiqimaoBot/{changelog.get_current_version()}"},
            timeout=_HTTP_TIMEOUT_SECONDS,
        ),
        "telemetry_writer": TelemetryWriter(
            cfg.runtime_dir / "telemetry",
            enabled=cfg.enable_interaction_telemetry,
            ttl_days=cfg.telemetry_ttl_days,
        ),
        "turn_trace_recorder": TurnTraceRecorder(
            enabled=cfg.enable_turn_trace,
            max_items=cfg.turn_trace_max_items,
        ),
    }


def _build_registries_and_persona_services(
    cfg: Settings,
    base: dict[str, Any],
    *,
    callbacks: BrainWiringCallbacks,
    video_source_client: VideoSourceClient | None,
    action_registry: ActionRegistry | None,
    skill_registry: SkillRegistry | None,
    action_registry_factory: ActionRegistryFactory | None,
    skill_registry_factory: SkillRegistryFactory | None,
) -> dict[str, Any]:
    memory: MemoryStore = base["memory"]
    llm: ModelGateway = base["llm"]
    state_engine: StateEngine = base["state_engine"]
    sealed: SealedSnapshot = base["sealed_snapshot"]
    local_perception: LocalPerceptionManager = base["local_perception"]
    runtime_ctx: RuntimeContext = base["runtime_ctx"]

    interest_service = InterestService(
        memory.interests,
        sealed.preset,
        cfg.interest_prompt_path,
        llm_caller=callbacks.make_bg_structured_caller("兴趣演化"),
    )
    reflection_service = ReflectionService(
        state_engine=state_engine,
        timeline=memory.timeline,
        interests=memory.interests,
        preset=sealed.preset,
        reflection_prompt_path=cfg.reflection_prompt_path,
        drift_prompt_path=cfg.drift_check_prompt_path,
        llm_caller=callbacks.make_bg_structured_caller(
            "夜间反思与漂移检查",
            model_getter=lambda: cfg.reflection_model,
        ),
    )
    lifecycle_scheduler = LifecycleScheduler(
        state_engine=state_engine,
        timeline=memory.timeline,
        preset=sealed.preset,
        prompt_path=cfg.proactive_prompt_path,
        llm_caller=callbacks.make_bg_structured_caller("主动分享评估", thinking_level="low"),
        enable_satiety=cfg.enable_satiety,
        runtime_state_repo=memory.runtime_state,
        scheduler_state_repo=memory.scheduler_state,
    )

    if skill_registry is not None:
        skills = skill_registry
    else:
        resolved_skill_factory = skill_registry_factory or default_skill_registry_factory
        skills = resolved_skill_factory(
            SkillWiringDeps(
                cfg=cfg,
                llm=llm,
                memory=memory,
                stickers=base["stickers"],
                video_source_client=video_source_client,
                local_embed_fn=local_perception.embed_texts,
                local_embedding_signature=lambda: local_perception.embedding_signature,
            )
        )
    sc_skill = skills.get_skill(StarCitizenGuideSkill.name)
    sc_guide_skill = sc_skill if isinstance(sc_skill, StarCitizenGuideSkill) else None
    vw_skill = skills.get_skill(VideoWatcherSkill.name)
    video_watcher_skill = vw_skill if isinstance(vw_skill, VideoWatcherSkill) else None

    if action_registry is not None:
        actions = action_registry
    else:
        resolved_action_factory = action_registry_factory or default_action_registry_factory
        actions = resolved_action_factory(
            ActionWiringDeps(
                cfg=cfg,
                memory=memory,
                stickers=base["stickers"],
                foods=base["foods"],
                knowledge=(sc_guide_skill.kb if sc_guide_skill is not None else None),
                knowledge_maintainer=base["knowledge_maintainer"],
            )
        )

    execution_guard = ExecutionGuard(
        outbound_intents=memory.runtime_state,
        max_calls_per_turn=cfg.tool_execution_max_calls_per_turn,
        cooldown_seconds=cfg.tool_execution_cooldown_seconds,
        allowed_groups=cfg.allowed_groups,
        allowed_private_users=cfg.allowed_private_users,
        is_muted=lambda sid: sid in runtime_ctx.muted_sessions,
    )
    auto_web_search = AutoWebSearchCoordinator(
        llm,
        enabled=cfg.enable_auto_web_search,
        cooldown_seconds=cfg.auto_web_search_cooldown_seconds,
        daily_limit_per_session=cfg.auto_web_search_daily_limit_per_session,
        timeout_seconds=cfg.auto_web_search_timeout_seconds,
    )
    return {
        "interest_service": interest_service,
        "reflection_service": reflection_service,
        "lifecycle_scheduler": lifecycle_scheduler,
        "skills": skills,
        "sc_guide_skill": sc_guide_skill,
        "video_watcher_skill": video_watcher_skill,
        "actions": actions,
        "execution_guard": execution_guard,
        "auto_web_search": auto_web_search,
    }


def build_brain_components(
    cfg: Settings,
    *,
    callbacks: BrainWiringCallbacks,
    video_source_client: VideoSourceClient | None = None,
    action_registry: ActionRegistry | None = None,
    skill_registry: SkillRegistry | None = None,
    action_registry_factory: ActionRegistryFactory | None = None,
    skill_registry_factory: SkillRegistryFactory | None = None,
) -> BrainComponents:
    """组合根入口：统一装配 `BotBrain` 全部核心引擎、注册表、服务与协作者。"""
    if action_registry is not None and action_registry_factory is not None:
        raise ValueError("action_registry 与 action_registry_factory 不能同时传入")
    if skill_registry is not None and skill_registry_factory is not None:
        raise ValueError("skill_registry 与 skill_registry_factory 不能同时传入")

    base = _seal_and_build_base_engines(cfg)
    reg = _build_registries_and_persona_services(
        cfg,
        base,
        callbacks=callbacks,
        video_source_client=video_source_client,
        action_registry=action_registry,
        skill_registry=skill_registry,
        action_registry_factory=action_registry_factory,
        skill_registry_factory=skill_registry_factory,
    )
    runtime_ctx: RuntimeContext = base["runtime_ctx"]
    memory: MemoryStore = base["memory"]
    llm: ModelGateway = base["llm"]
    state_engine: StateEngine = base["state_engine"]
    expression_planner = ExpressionPlanner()
    reply_pipeline = ReplyPipeline(
        PipelineDeps(callbacks.host),
        runtime_ctx=runtime_ctx,
        expression_planner=expression_planner,
    )
    debouncer: MessageDebouncer[PendingMessageItem] = MessageDebouncer(
        on_flush=callbacks.on_debouncer_flush,
        get_delay=lambda: cfg.message_debounce_seconds,
        max_items=_MAX_BURST_ITEMS,
    )
    learning_scheduler = LearningScheduler(
        callbacks.host,
        runtime_ctx=runtime_ctx,
        video_watcher_getter=callbacks.video_watcher_getter,
        sleep_hours_getter=lambda: state_engine.knobs.sleep_hours,
        bili_comment_callback=callbacks.maybe_comment_on_bili_browse,
    )
    trigger_policy = TriggerPolicy(callbacks.host, runtime_ctx=runtime_ctx)
    memory_approval_service = MemoryApprovalService(memory)
    desktop_service = DesktopBridgeService(
        cfg=cfg,
        memory=memory,
        state_engine=state_engine,
        runtime_ctx=runtime_ctx,
        llm=llm,
        foods=base["foods"],
        auto_web_search=reg["auto_web_search"],
        instance_dir=base["instance_dir"],
        feed_bot_callback=callbacks.feed_bot_callback,
        approval_service=memory_approval_service,
        turn_trace_recorder=base["turn_trace_recorder"],
    )
    llm.error_reporter.set_notify_callback(callbacks.notify_owners_on_llm_error)
    growth = ProfileGrowthService(cfg=cfg, memory=memory, llm=llm, spawn_task=callbacks.spawn_task)
    owner_memory = OwnerMemoryService(
        cfg=cfg, memory=memory, llm=llm, spawn_task=callbacks.spawn_task
    )
    commands = CommandHandler(
        cfg=cfg,
        memory=memory,
        llm=llm,
        skills=reg["skills"],
        stickers=base["stickers"],
        catchphrases=base["catchphrases"],
        memes=base["memes"],
        interjection=base["interjection"],
        debouncer=debouncer,
        actions=reg["actions"],
        growth=growth,
        owner_memory=owner_memory,
        changelog=base["changelog"],
        muted_sessions=runtime_ctx.muted_sessions,
        send_text=callbacks.noop_send_text,
        get_runtime_stats=lambda: (runtime_ctx.reply_count, runtime_ctx.cache_hit_count),
        on_reply_increment=callbacks.on_reply_increment,
        state_engine=state_engine,
        instance_id=base["active_instance_id"],
        foods=base["foods"],
        feed_bot=callbacks.feed_bot_callback,
        on_config_reloaded=callbacks.on_config_reloaded,
        get_adapter=runtime_ctx.adapters.get,
        trigger_bili_browse=callbacks.trigger_bili_browse,
        notify_owners_text=callbacks.notify_owners_text,
        listening_window=base["listening_window"],
        auto_web_search=reg["auto_web_search"],
        get_offline_gap_detected=lambda: runtime_ctx.lifecycle.offline_gap_detected,
        approval_service=memory_approval_service,
    )

    return BrainComponents(
        **base,
        **reg,
        expression_planner=expression_planner,
        reply_pipeline=reply_pipeline,
        debouncer=debouncer,
        global_attention=GlobalAttentionTracker(),
        learning_scheduler=learning_scheduler,
        trigger_policy=trigger_policy,
        memory_approval_service=memory_approval_service,
        desktop_service=desktop_service,
        growth=growth,
        owner_memory=owner_memory,
        commands=commands,
    )


__all__ = [
    "ActionRegistryFactory",
    "ActionWiringDeps",
    "BrainComponents",
    "BrainWiringCallbacks",
    "InstanceNotReadyError",
    "SkillRegistryFactory",
    "SkillWiringDeps",
    "build_brain_components",
    "build_default_action_registry",
    "build_default_skill_registry",
    "default_action_registry_factory",
    "default_skill_registry_factory",
]
