"""机器人核心大脑（全平台共用，基于命名空间会话/用户 ID 与可插拔技能架构）。

统一接收来自任意外设适配器的标准化消息，完成指令路由、记忆持久化、上下文注意力筛选、
主人全局记忆注入、可插拔领域技能检索、多模态对话与多气泡拟人回复，不依赖任何特定平台协议或特定游戏硬编码。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from actions import (
    ActionContext,
    ActionRegistry,
    FeedBotAction,
)
from core.auto_web_search import AutoWebSearchCoordinator
from core.brain_dispatch import dispatch_private_message
from core.brain_runtime import BrainRuntime
from core.changelog_tool import ChangelogManager
from core.cognition import ExpressionPlanner
from core.commands import CommandHandler
from core.config import Settings
from core.config_values import validate_desktop_bridge_host
from core.content_assets import (
    CatchphraseManager,
    FoodLexiconManager,
    MemeManager,
    PersonaLoreManager,
    StickerManager,
    StickerOcrCache,
    extract_sticker_tag,
)
from core.context_attention import AttentionKeywordManager, ContextAttentionEngine
from core.doctor import DoctorCheckResult, DoctorMode, DoctorReport, DoctorStatus
from core.execution_guard import ExecutionGuard
from core.identifiers import (
    DESKTOP_OWNER_SESSION_ID,
    DESKTOP_OWNER_USER_ID,
    DESKTOP_PLATFORM,
    ExternalMessageId,
    ExternalMessageIdInput,
    SessionId,
    UserId,
    extract_platform,
    extract_raw_id,
    is_owner_dm,
    make_dm_session_id_for_user,
    normalize_user_id,
)
from core.knowledge import KnowledgeBase, KnowledgeMaintainer
from core.learning_scheduler import LearningScheduler
from core.listening_window import GroupListeningWindowManager
from core.llm import MAX_TOOL_ROUNDS, ChatReplyResult, GeminiLLM
from core.llm_error_reporter import LLMErrorEvent
from core.llm_providers.protocol import ProviderCapability
from core.llm_providers.router import CircuitState
from core.media import download_and_prepare_images
from core.memory import MemoryStore, PrivacyMembrane
from core.memory.living_memory_store import (
    MAX_NEEDS_APPROVAL_CANDIDATES,
    CandidateConflictStatus,
    CandidateSourceKind,
)
from core.memory.migrations import LATEST_SCHEMA_VERSION, MINIMUM_SUPPORTED_SCHEMA_VERSION
from core.memory.runtime_state_store import make_risk_global_session_id
from core.owner_memory import OwnerMemoryService
from core.pacing import (
    BotPeerBreaker,
    DynamicInterjectionTracker,
    GroupCooldown,
    MessageDebouncer,
)
from core.path_policy import inspect_path_readonly
from core.perception import LocalPerceptionManager, format_ocr_background_caption
from core.persona import (
    DialogueCueRenderer,
    InstanceManager,
    InterestService,
    LifecycleScheduler,
    ProactiveDecision,
    ReflectionService,
    SealedSnapshot,
    StateEngine,
)
from core.persona.affect_flavors import (
    AffectStimulus,
    advance_flavors,
    apply_affect_stimuli,
)
from core.profile_growth import ProfileGrowthService
from core.protocol import (
    ChannelAdapter,
    IncomingMessage,
    SendOutcome,
    SendStatus,
    SessionScope,
    derive_channel_profile,
)
from core.reply_pipeline import ReplyPipeline, _PendingMessageItem
from core.runtime_context import RuntimeContext
from core.simulation import GlobalAttentionTracker
from core.telemetry import TelemetryWriter
from core.trigger_policy import TriggerPolicy
from core.wiring import (
    ActionRegistryFactory,
    ActionWiringDeps,
    SkillRegistryFactory,
    SkillWiringDeps,
    default_action_registry_factory,
    default_skill_registry_factory,
)
from platform_constants import BILI_PLATFORM_NAME, DEFAULT_IM_PLATFORM
from skills import SkillRegistry, StarCitizenGuideSkill, VideoWatcherSkill
from skills.video_watcher.protocols import VideoSourceClient

logger = logging.getLogger("jiqimao.brain")

# === 运行时缓存与拟人交互常数 ===
_MAX_BURST_ITEMS: int = 5
_HTTP_TIMEOUT_SECONDS: float = 15.0
_AUTO_CAPTION_MAX_IMAGES: int = 2
_MAX_SQLITE_INT64: int = (1 << 63) - 1
_DESKTOP_TOUCH_ZONES: frozenset[str] = frozenset({"head", "cheek", "body"})
_DESKTOP_TOUCH_GESTURES: frozenset[str] = frozenset({"tap", "double_tap", "stroke"})


class InstanceNotReadyError(RuntimeError):
    """目标 MUAI 实例尚未封存或迁移，禁止静默退回旧库或空库。"""


class BotBrain:
    """跨平台共用大脑（MUAI v2 唯一主路径），统一管理实例状态、记忆、技能、注意力与互动工具。"""

    def __init__(
        self,
        cfg: Settings,
        *,
        video_source_client: VideoSourceClient | None = None,
        action_registry: ActionRegistry | None = None,
        skill_registry: SkillRegistry | None = None,
        action_registry_factory: ActionRegistryFactory | None = None,
        skill_registry_factory: SkillRegistryFactory | None = None,
    ) -> None:
        if action_registry is not None and action_registry_factory is not None:
            raise ValueError("action_registry 与 action_registry_factory 不能同时传入")
        if skill_registry is not None and skill_registry_factory is not None:
            raise ValueError("skill_registry 与 skill_registry_factory 不能同时传入")
        self.cfg = cfg
        self.active_instance_id: str = cfg.resolve_active_instance_id()
        self.instance_manager = InstanceManager(cfg.personas_dir, cfg.instances_dir)
        snapshot_path = cfg.instances_dir / self.active_instance_id / "id_snapshot.md"
        if not snapshot_path.is_file():
            raise InstanceNotReadyError(
                f"MUAI 实例 `{self.active_instance_id}` 尚未封存（缺少 {snapshot_path}）。\n"
                "请先通过 InstanceManager.seal() 从 personas/ 封存实例后再启动。"
            )
        # 强制校验 SHA-256 指纹：篡改立即抛 SnapshotTamperedError
        self.sealed_snapshot: SealedSnapshot = self.instance_manager.verify_snapshot(
            self.active_instance_id
        )
        self.instance_dir: Path = self.sealed_snapshot.instance_dir
        self.memory = MemoryStore(self.instance_dir / "memory.db")
        self.runtime_ctx = RuntimeContext(
            runtime=BrainRuntime(),
            scheduler_state_repo=self.memory.scheduler_state,
        )
        self.runtime_ctx.restore_from_store()
        self.privacy_membrane = PrivacyMembrane(self.memory)
        self.llm = GeminiLLM(cfg, budget_store=self.memory.token_budget)
        self.dialogue_renderer = DialogueCueRenderer(cfg.dialogue_cue_template_path)
        self.fixed_system_prefix: str = (
            cfg.system_prompt
            if cfg.prompt_profile == "slim"
            else self.dialogue_renderer.render_fixed_prefix(self.sealed_snapshot.preset)
        )
        self.state_engine = StateEngine(
            self.memory.db,
            knobs=self.sealed_snapshot.preset.knobs,
            cue_overrides=self.sealed_snapshot.preset.cue_overrides,
            enable_satiety=cfg.enable_satiety,
            satiety_decay_per_hour=cfg.satiety_decay_per_hour,
        )
        self.interest_service = InterestService(
            self.memory.interests,
            self.sealed_snapshot.preset,
            cfg.interest_prompt_path,
            llm_caller=self._make_bg_structured_caller("兴趣演化"),
        )
        self.reflection_service = ReflectionService(
            state_engine=self.state_engine,
            timeline=self.memory.timeline,
            interests=self.memory.interests,
            preset=self.sealed_snapshot.preset,
            reflection_prompt_path=cfg.reflection_prompt_path,
            drift_prompt_path=cfg.drift_check_prompt_path,
            llm_caller=self._make_bg_structured_caller(
                "夜间反思与漂移检查",
                model_getter=lambda: self.cfg.reflection_model,
            ),
        )
        self.lifecycle_scheduler = LifecycleScheduler(
            state_engine=self.state_engine,
            timeline=self.memory.timeline,
            preset=self.sealed_snapshot.preset,
            prompt_path=cfg.proactive_prompt_path,
            llm_caller=self._make_bg_structured_caller("主动分享评估", thinking_level="low"),
            enable_satiety=cfg.enable_satiety,
            runtime_state_repo=self.memory.runtime_state,
            scheduler_state_repo=self.memory.scheduler_state,
        )
        self.knowledge_maintainer = KnowledgeMaintainer(
            self.instance_dir,
            cfg.knowledge_prompt_path,
            persona_name=self.sealed_snapshot.preset.display_name,
        )
        self.cooldown = GroupCooldown(
            normal_seconds=cfg.group_cooldown_seconds,
            at_seconds=cfg.at_cooldown_seconds,
            per_group_seconds=cfg.group_cooldowns,
        )
        self.interjection = DynamicInterjectionTracker()
        self.peer_breaker = BotPeerBreaker()
        self.listening_window = GroupListeningWindowManager(
            direct_window_seconds=cfg.direct_listen_window_seconds,
            random_window_range=cfg.random_listen_window_range,
            roll_cooldown_seconds=cfg.random_listen_roll_cooldown_seconds,
            max_duty_cycle=cfg.listen_max_duty_cycle,
            ring_buffer_size=cfg.dormant_ring_buffer_size,
        )
        self.attention = ContextAttentionEngine()
        self.attention_keywords = AttentionKeywordManager(cfg.attention_keywords_path)
        self.stickers = StickerManager(cfg.stickers_dir)
        self.sticker_ocr_cache = StickerOcrCache(
            cfg.runtime_dir / "cache" / "sticker_ocr_index.json"
        )
        self.local_perception = LocalPerceptionManager(cfg)
        self.foods = FoodLexiconManager(cfg.foods_path)
        self.persona_lore = PersonaLoreManager(cfg.persona_lore_path)
        self.catchphrases = CatchphraseManager(cfg.catchphrases_path)
        self.memes = MemeManager(cfg.memes_path)
        self.changelog = ChangelogManager(cfg.changelog_path)
        self.http_client = httpx.AsyncClient(
            headers={"User-Agent": f"JiqimaoBot/{self.changelog.get_current_version()}"},
            timeout=_HTTP_TIMEOUT_SECONDS,
        )
        self.telemetry_writer = TelemetryWriter(
            cfg.runtime_dir / "telemetry",
            enabled=cfg.enable_interaction_telemetry,
            ttl_days=cfg.telemetry_ttl_days,
        )

        # 组合根注入或默认工厂装配领域技能与互动工具（仅经 core.wiring，不重复构造核心单实例）
        if skill_registry is not None:
            self.skills = skill_registry
        else:
            resolved_skill_factory = skill_registry_factory or default_skill_registry_factory
            self.skills = resolved_skill_factory(
                SkillWiringDeps(
                    cfg=cfg,
                    llm=self.llm,
                    memory=self.memory,
                    stickers=self.stickers,
                    video_source_client=video_source_client,
                    local_embed_fn=self.local_perception.embed_texts,
                    local_embedding_signature=lambda: self.local_perception.embedding_signature,
                )
            )
        sc_skill = self.skills.get_skill(StarCitizenGuideSkill.name)
        self._sc_guide_skill: StarCitizenGuideSkill | None = (
            sc_skill if isinstance(sc_skill, StarCitizenGuideSkill) else None
        )
        vw_skill = self.skills.get_skill(VideoWatcherSkill.name)
        self._video_watcher_skill: VideoWatcherSkill | None = (
            vw_skill if isinstance(vw_skill, VideoWatcherSkill) else None
        )

        if action_registry is not None:
            self.actions = action_registry
        else:
            resolved_action_factory = action_registry_factory or default_action_registry_factory
            self.actions = resolved_action_factory(
                ActionWiringDeps(
                    cfg=cfg,
                    memory=self.memory,
                    stickers=self.stickers,
                    foods=self.foods,
                    knowledge=(
                        self._sc_guide_skill.kb if self._sc_guide_skill is not None else None
                    ),
                    knowledge_maintainer=self.knowledge_maintainer,
                )
            )

        self.execution_guard = ExecutionGuard(
            outbound_intents=self.memory.runtime_state,
            max_calls_per_turn=cfg.tool_execution_max_calls_per_turn,
            cooldown_seconds=cfg.tool_execution_cooldown_seconds,
            allowed_groups=cfg.allowed_groups,
            allowed_private_users=cfg.allowed_private_users,
            is_muted=lambda sid: sid in self.runtime_ctx.muted_sessions,
        )
        self.auto_web_search = AutoWebSearchCoordinator(
            self.llm,
            enabled=cfg.enable_auto_web_search,
            cooldown_seconds=cfg.auto_web_search_cooldown_seconds,
            daily_limit_per_session=cfg.auto_web_search_daily_limit_per_session,
            timeout_seconds=cfg.auto_web_search_timeout_seconds,
        )

        self.expression_planner = ExpressionPlanner()
        self._reply_pipeline = ReplyPipeline(
            self,
            runtime_ctx=self.runtime_ctx,
            expression_planner=self.expression_planner,
        )
        self._active_flush_tasks_by_session: dict[SessionId, set[asyncio.Task[Any]]] = {}
        self.debouncer: MessageDebouncer[_PendingMessageItem] = MessageDebouncer(
            on_flush=self._on_debouncer_flush,
            get_delay=lambda: self.cfg.message_debounce_seconds,
            max_items=_MAX_BURST_ITEMS,
        )

        # 单一事实源运行时状态（由 RuntimeContext 集中持有，四大协作者显式经 runtime_ctx 读写）
        self.global_attention = GlobalAttentionTracker()
        self._runtime = self.runtime_ctx.runtime
        self._bg_tasks = self._runtime.bg_tasks
        self._session_locks = self._runtime.session_locks
        self._bot_sent_msg_ids = self._runtime.bot_sent_msg_ids
        self._seen_event_msg_queue = self._runtime.seen_event_msg_queue
        self._seen_event_msg_set = self._runtime.seen_event_msg_set

        # 装配三大平级协作器
        self._learning_scheduler = LearningScheduler(
            self,
            runtime_ctx=self.runtime_ctx,
            video_watcher_getter=lambda: self.video_watcher,
            sleep_hours_getter=lambda: self.state_engine.knobs.sleep_hours,
            bili_comment_callback=self._maybe_comment_on_bili_browse,
        )
        self._trigger_policy = TriggerPolicy(self, runtime_ctx=self.runtime_ctx)
        self._wake_probe_stop_event: asyncio.Event | None = None
        self._wake_probe_task: asyncio.Task[Any] | None = None
        self._lifecycle_bootstrapped: bool = False
        self._last_desktop_touch_ts: int = 0

        self.llm.error_reporter.set_notify_callback(self._notify_owners_on_llm_error)

        self.growth = ProfileGrowthService(
            cfg=cfg,
            memory=self.memory,
            llm=self.llm,
            spawn_task=self._spawn_task,
        )
        self.owner_memory = OwnerMemoryService(
            cfg=cfg,
            memory=self.memory,
            llm=self.llm,
            spawn_task=self._spawn_task,
        )
        self.commands = CommandHandler(
            cfg=cfg,
            memory=self.memory,
            llm=self.llm,
            skills=self.skills,
            stickers=self.stickers,
            catchphrases=self.catchphrases,
            memes=self.memes,
            interjection=self.interjection,
            debouncer=self.debouncer,
            actions=self.actions,
            growth=self.growth,
            owner_memory=self.owner_memory,
            changelog=self.changelog,
            muted_sessions=self.runtime_ctx.muted_sessions,
            send_text=self._noop_send_text,
            get_runtime_stats=lambda: (
                self.runtime_ctx.reply_count,
                self.runtime_ctx.cache_hit_count,
            ),
            on_reply_increment=self._inc_reply_count,
            state_engine=self.state_engine,
            instance_id=self.active_instance_id,
            foods=self.foods,
            feed_bot=self._feed_bot_callback,
            on_config_reloaded=self._sync_reloaded_config,
            get_adapter=self.runtime_ctx.adapters.get,
            trigger_bili_browse=lambda: self.run_bili_auto_browse_tick(force=True),
            notify_owners_text=self.notify_owners_text,
            listening_window=self.listening_window,
            auto_web_search=self.auto_web_search,
            get_offline_gap_detected=lambda: self.runtime_ctx.lifecycle.offline_gap_detected,
        )

    def _make_bg_structured_caller(
        self,
        operation: str,
        *,
        thinking_level: str | None = None,
        model_getter: Callable[[], str] | None = None,
    ):
        async def _call(prompt: str, schema: dict[str, Any]) -> Any:
            model_override = model_getter() if model_getter is not None else None
            return await self.llm.generate_structured_json(
                prompt=prompt,
                response_schema=schema,
                operation=operation,
                thinking_level=thinking_level,
                model_override=model_override,
            )

        return _call

    @staticmethod
    def _is_self_reflection_query(text: str) -> bool:
        return TriggerPolicy.is_self_reflection_query(text)

    @staticmethod
    def _is_question_mode(text: str) -> bool:
        return TriggerPolicy.is_question_mode(text)

    def _build_self_knowledge_context(self, *, include_diary: bool = False) -> str:
        return self._trigger_policy.build_self_knowledge_context(include_diary=include_diary)

    # === RuntimeContext 兼容薄代理属性（仅覆盖既有外部单测零回归） ===
    @property
    def _adapters(self) -> dict[str, ChannelAdapter]:
        return self.runtime_ctx.adapters

    @property
    def _muted_sessions(self) -> set[SessionId]:
        return self.runtime_ctx.muted_sessions

    @property
    def _interest_pending_msgs(self) -> dict[SessionId, int]:
        return self.runtime_ctx.interest_pending_msgs

    @property
    def _knowledge_pending_msgs(self) -> dict[SessionId, int]:
        return self.runtime_ctx.knowledge_pending_msgs

    @property
    def _learning_loop_task(self) -> asyncio.Task[Any] | None:
        return self.runtime_ctx.learning_loop_task

    @_learning_loop_task.setter
    def _learning_loop_task(self, value: asyncio.Task[Any] | None) -> None:
        self.runtime_ctx.learning_loop_task = value

    @property
    def _last_bili_browse_ts(self) -> int:
        return self.runtime_ctx.bili_browse.last_browse_ts

    @_last_bili_browse_ts.setter
    def _last_bili_browse_ts(self, value: int) -> None:
        self.runtime_ctx.bili_browse.last_browse_ts = max(0, int(value))

    @property
    def _next_bili_browse_interval_sec(self) -> float:
        return self.runtime_ctx.bili_browse.next_interval_sec

    @_next_bili_browse_interval_sec.setter
    def _next_bili_browse_interval_sec(self, value: float) -> None:
        self.runtime_ctx.bili_browse.next_interval_sec = max(0.0, float(value))

    @property
    def _bili_browse_failure_until_ts(self) -> int:
        return self.runtime_ctx.bili_browse.failure_until_ts

    @_bili_browse_failure_until_ts.setter
    def _bili_browse_failure_until_ts(self, value: int) -> None:
        self.runtime_ctx.bili_browse.failure_until_ts = max(0, int(value))

    @property
    def _last_proactive_loop_ts(self) -> float:
        return self.runtime_ctx.last_proactive_loop_ts

    @_last_proactive_loop_ts.setter
    def _last_proactive_loop_ts(self, value: float) -> None:
        self.runtime_ctx.last_proactive_loop_ts = float(value)

    @property
    def _reply_count(self) -> int:
        return self.runtime_ctx.reply_count

    @_reply_count.setter
    def _reply_count(self, value: int) -> None:
        self.runtime_ctx.reply_count = max(0, int(value))

    @property
    def _cache_hit_count(self) -> int:
        return self.runtime_ctx.cache_hit_count

    @_cache_hit_count.setter
    def _cache_hit_count(self, value: int) -> None:
        self.runtime_ctx.cache_hit_count = max(0, int(value))

    def register_adapter(self, adapter: ChannelAdapter) -> None:
        """注册平台外设实例（供后台异常告警等主动私聊通知路由使用）。"""
        plat = (
            getattr(adapter, "platform_name", "") or DEFAULT_IM_PLATFORM
        ).strip().lower() or DEFAULT_IM_PLATFORM
        self.runtime_ctx.adapters[plat] = adapter

    def on_platform_connection_change(self, platform: str, connected: bool) -> None:
        """接收组合根注入的外设连接状态变更回调，更新核心 2 态就绪门控。"""
        self.runtime_ctx.lifecycle.on_platform_connection_change(platform, connected)

    async def notify_owners_text(self, text: str) -> bool:
        """通过已注册的 QQ（或对应平台）外设向所有主人发送纯文本私聊告警/通知。"""
        if not self.cfg.owner_users or not (text or "").strip():
            return False
        any_sent = False
        for owner_uid in sorted(self.cfg.owner_users):
            plat = extract_platform(owner_uid, default=DEFAULT_IM_PLATFORM)
            adapter = self.runtime_ctx.adapters.get(plat) or self.runtime_ctx.adapters.get(
                DEFAULT_IM_PLATFORM
            )
            if adapter is None:
                continue
            raw_target = extract_raw_id(owner_uid)
            sent_id = await self._send_via_adapter_text(
                adapter,
                target_id=raw_target,
                text=text.strip(),
                is_private=True,
            )
            if sent_id is not None:
                any_sent = True
        return any_sent

    async def _notify_owners_on_llm_error(self, event: LLMErrorEvent) -> bool:
        """当 LLM 报错时，通过已注册的 QQ（或对应平台）外设向主人发送私聊诊断通知。"""
        if not self.cfg.owner_users:
            return False
        dm_text = self.llm.error_reporter.format_owner_dm(event, bot_name=self.cfg.bot_name)
        return await self.notify_owners_text(dm_text)

    @property
    def kb(self) -> KnowledgeBase | None:
        """兼容访问内置攻略技能的知识库实例。"""
        return self._sc_guide_skill.kb if self._sc_guide_skill is not None else None

    @staticmethod
    async def _noop_send_text(**kwargs: Any) -> ExternalMessageId | None:
        return None

    def _inc_reply_count(self) -> None:
        self.runtime_ctx.increment_reply_count()

    def _is_duplicate_event_message(
        self, session_id: SessionId, message_id: ExternalMessageIdInput
    ) -> bool:
        """按 `(session_id, message_id)` 去重，防止协议端重复推送导致重复回复。"""
        return self._runtime.is_duplicate_event_message(session_id, message_id)

    def _get_session_lock(self, session_id: SessionId) -> asyncio.Lock:
        return self._runtime.get_session_lock(session_id)

    def _spawn_task(self, coro: Any) -> asyncio.Task[Any]:
        return self._runtime.spawn_task(coro)

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._runtime.on_task_done(task)

    def _remember_bot_sent_id(self, msg_id: ExternalMessageIdInput) -> ExternalMessageId | None:
        return self._runtime.remember_bot_sent_id(msg_id)

    async def _send_via_adapter_text(
        self,
        adapter: ChannelAdapter,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        msg_id = await adapter.send_text(
            target_id=target_id,
            text=text,
            is_private=is_private,
            reply_message_id=reply_message_id,
        )
        return self._remember_bot_sent_id(msg_id)

    async def _send_via_adapter_image(
        self,
        adapter: ChannelAdapter,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
    ) -> ExternalMessageId | None:
        msg_id = await adapter.send_image(
            target_id=target_id,
            image_path=image_path,
            is_private=is_private,
            at_user_ids=at_user_ids,
        )
        return self._remember_bot_sent_id(msg_id)

    async def _send_via_adapter_text_with_outcome(
        self,
        adapter: ChannelAdapter,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> SendOutcome:
        with_outcome = getattr(adapter, "send_text_with_outcome", None)
        if callable(with_outcome):
            outcome = await with_outcome(
                target_id=target_id,
                text=text,
                is_private=is_private,
                reply_message_id=reply_message_id,
            )
            if isinstance(outcome, SendOutcome):
                if outcome.status is SendStatus.SENT and outcome.message_id is not None:
                    self._remember_bot_sent_id(outcome.message_id)
                return outcome
        msg_id = await self._send_via_adapter_text(
            adapter,
            target_id=target_id,
            text=text,
            is_private=is_private,
            reply_message_id=reply_message_id,
        )
        if msg_id is not None:
            return SendOutcome(status=SendStatus.SENT, message_id=msg_id)
        return SendOutcome(status=SendStatus.FAILED, reason="send_text_returned_none")

    async def _send_via_adapter_image_with_outcome(
        self,
        adapter: ChannelAdapter,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
    ) -> SendOutcome:
        with_outcome = getattr(adapter, "send_image_with_outcome", None)
        if callable(with_outcome):
            outcome = await with_outcome(
                target_id=target_id,
                image_path=image_path,
                is_private=is_private,
                at_user_ids=at_user_ids,
            )
            if isinstance(outcome, SendOutcome):
                if outcome.status is SendStatus.SENT and outcome.message_id is not None:
                    self._remember_bot_sent_id(outcome.message_id)
                return outcome
        msg_id = await self._send_via_adapter_image(
            adapter,
            target_id=target_id,
            image_path=image_path,
            is_private=is_private,
            at_user_ids=at_user_ids,
        )
        if msg_id is not None:
            return SendOutcome(status=SendStatus.SENT, message_id=msg_id)
        return SendOutcome(status=SendStatus.FAILED, reason="send_image_returned_none")

    def _roll_available_stickers(self, session_id: SessionId) -> list[str]:
        prob = self.cfg.sticker_reply_probability
        if prob <= 0 or random.random() >= prob:
            return []
        return self.stickers.get_shuffled_candidates(session_id)

    async def _resolve_quoted_message(
        self,
        adapter: ChannelAdapter,
        session_id: SessionId,
        reply_message_id: ExternalMessageIdInput,
        self_id: UserId,
    ) -> tuple[str, list[str]]:
        if reply_message_id is None:
            return "", []
        stored = self.memory.get_message_by_platform_id(session_id, reply_message_id)
        if stored is not None:
            return f"{stored.nickname}: {stored.content}", list(stored.image_urls)
        return await adapter.fetch_quoted_message(
            session_id=session_id,
            reply_message_id=reply_message_id,
            self_id=self_id,
        )

    async def _caption_message_background(
        self,
        row_id: int,
        image_urls: list[str],
        session_id: SessionId = "",
    ) -> None:
        """后台静默识图归档（带 SHA256 哈希缓存，高频表情包永久只识一次）。"""
        images = await download_and_prepare_images(
            image_urls,
            self.http_client,
            max_count=_AUTO_CAPTION_MAX_IMAGES,
        )
        if not images:
            return
        captions: list[str] = []
        for img in images:
            cached = self.memory.get_image_caption_cache(img.sha256)
            if cached:
                self.runtime_ctx.increment_cache_hit_count()
                captions.append(cached)
                continue
            if self.local_perception.ocr_enabled:
                ocr_res = await self.local_perception.recognize_image(img.data)
                if self.local_perception.should_intercept_cloud_vision(
                    ocr_res,
                    is_animated=img.is_animated,
                ):
                    ocr_caption = format_ocr_background_caption(ocr_res)
                    if ocr_caption:
                        # 仅写回当前消息行，绝不写入跨会话共享 image_cache
                        captions.append(ocr_caption)
                        continue
            desc = await self.llm.describe_images([img], session_id=session_id)
            if desc:
                self.memory.save_image_caption_cache(img.sha256, desc)
                captions.append(desc)
        if captions:
            self.memory.update_image_caption(row_id, "；".join(captions))

    def _sync_reloaded_config(self) -> None:
        self.cooldown.normal_seconds = self.cfg.group_cooldown_seconds
        self.cooldown.at_seconds = self.cfg.at_cooldown_seconds
        self.cooldown.per_group_seconds = dict(self.cfg.group_cooldowns)
        self.state_engine.enable_satiety = self.cfg.enable_satiety
        self.state_engine.satiety_decay_per_hour = self.cfg.satiety_decay_per_hour
        self.lifecycle_scheduler.enable_satiety = self.cfg.enable_satiety
        self.listening_window.update_config(
            direct_window_seconds=self.cfg.direct_listen_window_seconds,
            random_window_range=self.cfg.random_listen_window_range,
            roll_cooldown_seconds=self.cfg.random_listen_roll_cooldown_seconds,
            max_duty_cycle=self.cfg.listen_max_duty_cycle,
            ring_buffer_size=self.cfg.dormant_ring_buffer_size,
        )
        self.telemetry_writer.update_config(
            enabled=self.cfg.enable_interaction_telemetry,
            ttl_days=self.cfg.telemetry_ttl_days,
        )
        self.local_perception.update_config(self.cfg)
        self.execution_guard.update_config(
            max_calls_per_turn=self.cfg.tool_execution_max_calls_per_turn,
            cooldown_seconds=self.cfg.tool_execution_cooldown_seconds,
            allowed_groups=self.cfg.allowed_groups,
            allowed_private_users=self.cfg.allowed_private_users,
        )
        self.auto_web_search.update_config(
            enabled=self.cfg.enable_auto_web_search,
            cooldown_seconds=self.cfg.auto_web_search_cooldown_seconds,
            daily_limit_per_session=self.cfg.auto_web_search_daily_limit_per_session,
            timeout_seconds=self.cfg.auto_web_search_timeout_seconds,
        )
        if self.cfg.enable_satiety and "feed_bot_ai" not in self.actions.list_tool_names():
            self.actions.register(
                FeedBotAction(
                    foods=self.foods,
                    stickers=self.stickers,
                    is_enabled=lambda: self.cfg.enable_satiety,
                )
            )
        self.runtime_ctx.seen_unallowed_groups.clear()
        self.runtime_ctx.seen_unallowed_users.clear()

    def _is_owner(self, user_id: UserId) -> bool:
        return normalize_user_id(user_id) in self.cfg.owner_users

    def _is_admin(self, user_id: UserId) -> bool:
        uid = normalize_user_id(user_id)
        return uid in self.cfg.admin_users or uid in self.cfg.owner_users

    def _record_action_reply_sent(self, session_id: SessionId, is_direct: bool) -> None:
        self.cooldown.mark_replied(session_id)
        self.interjection.record_bot_reply(
            session_id,
            is_direct=is_direct,
            active_window=self.cfg.active_chat_window_seconds,
        )
        self.runtime_ctx.increment_reply_count()
        self.actions.notify_bot_replied(session_id)

    def _save_action_assistant_message(
        self,
        session_id: SessionId,
        msg_id: ExternalMessageIdInput,
        self_id: UserId,
        content: str,
    ) -> None:
        self.memory.save_message(
            session_id=session_id,
            message_id=msg_id,
            user_id=self_id,
            nickname=self.cfg.bot_name,
            role="assistant",
            content=content,
        )

    def _feed_bot_callback(self, raw_food: str, session_id: SessionId) -> dict[str, Any]:
        """供自然语言 FeedBotAction 调用的本地 0 Token 投喂回调。"""
        entry = self.foods.resolve_food(raw_food)
        now_ts = int(time.time())
        res = self.state_engine.feed(
            food_name=entry.name,
            satiety_delta=entry.satiety_delta,
            mood_delta=entry.mood_delta,
            session_id=session_id,
            now_ts=now_ts,
        )
        if res.accepted:
            try:
                self.memory.timeline.add_event(
                    event_type="fed_snack",
                    first_person_summary=f"刚才吃到了「{entry.name}」，现在感觉{res.satiety_label}",
                    sanitized_source_platform="internal",
                    source_ref_id=f"feed:{now_ts}",
                    mood_tag=("dislike" if entry.mood_delta < 0 else "fed"),
                    timestamp=now_ts,
                )
            except Exception as exc:
                logger.debug("记录自然语言投喂时间线失败（已忽略）: %s", exc)
            if (
                self.cfg.enable_affect_flavors
                and is_owner_dm(session_id, self.cfg.owner_users)
                and entry.mood_delta >= 0
            ):
                try:
                    current_affect = self.state_engine.get_affect_flavors()
                    next_affect = apply_affect_stimuli(
                        current_affect,
                        (
                            AffectStimulus(
                                flavor_id="joy_smug",
                                delta=0.35,
                                target_scope="owner",
                                confidence=1.0,
                                source="feed",
                            ),
                        ),
                        now_ts=now_ts,
                        offline_gap_detected=self.runtime_ctx.lifecycle.offline_gap_detected,
                        habituation_window_seconds=self.cfg.affect_flavors_habituation_window_seconds,
                        low_confidence_threshold=self.cfg.affect_flavors_low_confidence_threshold,
                        is_owner_turn=True,
                    )
                    self.state_engine.save_affect_flavors(next_affect)
                except Exception as exc:
                    logger.debug("主人私聊投喂更新情绪味道失败（已忽略）: %s", exc)
        return {
            "accepted": res.accepted,
            "rejected_reason": res.rejected_reason,
            "food_name": res.food_name,
            "satiety_before": res.satiety_before,
            "satiety_after": res.satiety_after,
            "mood_before": res.mood_before,
            "mood_after": res.mood_after,
            "satiety_label": res.satiety_label,
            "mood_delta": entry.mood_delta,
            "applied_mood_delta": res.applied_mood_delta,
            "reaction": entry.reaction,
        }

    def _build_action_context(
        self,
        adapter: ChannelAdapter,
        *,
        platform: str,
        session_id: SessionId,
        target_id: str,
        user_id: UserId,
        self_id: UserId,
        text: str,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
        is_at_bot: bool = False,
        has_images: bool = False,
        has_pending_burst: bool = False,
        is_direct_signal: bool = False,
    ) -> ActionContext:
        async def _send_text(**kwargs: Any) -> ExternalMessageId | None:
            return await self._send_via_adapter_text(adapter, **kwargs)

        async def _send_image(**kwargs: Any) -> ExternalMessageId | None:
            return await self._send_via_adapter_image(adapter, **kwargs)

        return ActionContext(
            platform=platform,
            session_id=session_id,
            target_id=target_id,
            user_id=user_id,
            self_id=self_id,
            text=text,
            is_private=is_private,
            at_user_ids=list(at_user_ids),
            is_at_bot=is_at_bot,
            has_images=has_images,
            has_pending_burst=has_pending_burst,
            is_direct_signal=is_direct_signal,
            is_public_channel=bool(adapter.capabilities.is_public_channel),
            command_prefix=self.cfg.command_prefix,
            base_reply_probability=(
                0.0 if is_private else self.cfg.get_reply_probability(session_id)
            ),
            repeat_plus_one_probability=self.cfg.repeat_plus_one_probability,
            send_text=_send_text,
            send_image=_send_image,
            get_session_lock=self._get_session_lock,
            is_muted=lambda sid: sid in self.runtime_ctx.muted_sessions,
            can_reply=lambda sid, direct: self.cooldown.can_reply(sid, is_direct=direct),
            mark_cooldown=self.cooldown.mark_replied,
            record_reply_sent=self._record_action_reply_sent,
            save_assistant_message=self._save_action_assistant_message,
            resolve_nickname_to_user_id=self.memory.find_user_id_by_nickname,
            feed_bot=self._feed_bot_callback,
            spawn_task=self._spawn_task,
        )

    def _build_owner_memory_context(self, **kwargs: Any) -> str:
        is_private = bool(kwargs.get("is_private", False))
        dm_peer_user_id = str(kwargs.get("dm_peer_user_id", "") or "")
        if (
            is_private
            and self.cfg.enable_owner_memory
            and self.cfg.enable_desktop_bridge
            and dm_peer_user_id in self.cfg.owner_users
        ):
            # 桌面主人与规范主主人在各自私聊内共享 owner_memories，绝不启用 identity_links 自动推断，
            # 亦不影响群聊/公域隔离路径。
            owner_ids: list[UserId] = [dm_peer_user_id]
            canonical = self.canonical_owner_user_id
            if canonical and canonical not in owner_ids:
                owner_ids.append(canonical)
            if (
                DESKTOP_OWNER_USER_ID in self.cfg.owner_users
                and DESKTOP_OWNER_USER_ID not in owner_ids
            ):
                owner_ids.append(DESKTOP_OWNER_USER_ID)
            return self.owner_memory.build_prompt_context(
                owner_ids,
                is_private=True,
                owner_present=True,
                current_text=str(kwargs.get("query_text", "") or ""),
            )
        return self._trigger_policy.build_owner_memory_context(**kwargs)

    # === DesktopBridgePorts 薄委托实现（零 HTTP/WS/UI 逻辑，零 adapters/tools 导入） ===
    @property
    def canonical_owner_user_id(self) -> UserId:
        return self.cfg.canonical_owner_user_id

    def _count_needs_approval_readonly(self, *, now_ts: int) -> int:
        living = getattr(self.memory, "living", None)
        if living is None:
            return 0
        count_fn = getattr(living, "count_needs_approval_candidates", None)
        if callable(count_fn):
            return max(0, int(count_fn(now_ts=now_ts)))
        return 0

    def _count_pending_candidates_readonly(self, *, now_ts: int) -> int:
        living = getattr(self.memory, "living", None)
        if living is None:
            return 0
        count_fn = getattr(living, "count_pending_candidates", None)
        if callable(count_fn):
            return max(0, int(count_fn(now_ts=now_ts)))
        return 0

    def get_desktop_state_payload(self) -> Mapping[str, Any]:
        now_ts = int(time.time())
        st = self.state_engine.advance_time(now_ts, persist=False, update_last_active=False)
        lifecycle = self.runtime_ctx.lifecycle
        affect_summary = self.state_engine.get_affect_readonly_summary(
            now_ts=now_ts,
            enabled=bool(self.cfg.enable_affect_flavors),
            offline_gap_detected=bool(lifecycle.offline_gap_detected),
        )
        wake_hint = lifecycle.peek_wake_hint()
        episode = lifecycle.last_sleep_episode
        wake_state = {
            "local_ready": bool(lifecycle.local_ready),
            "wake_generation": int(lifecycle.wake_generation),
            "offline_gap_detected": bool(lifecycle.offline_gap_detected),
            "is_awake_recently": bool(wake_hint),
            "wake_hint": wake_hint,
            "last_sleep_cause": episode.cause.value if episode is not None else "",
            "last_sleep_duration_sec": int(episode.duration_sec) if episode is not None else 0,
        }
        intensity_by_id: dict[str, float] = {}
        if affect_summary.enabled and affect_summary.active_items:
            advanced_affect = advance_flavors(
                self.state_engine.get_affect_flavors(),
                now_ts,
                offline_gap_detected=bool(lifecycle.offline_gap_detected),
            )
            for af in advanced_affect.active:
                intensity_by_id[str(af.flavor_id)] = round(
                    max(0.0, min(1.0, float(af.intensity))), 3
                )
        active_items_out = [
            {
                **dict(item),
                "intensity": intensity_by_id.get(str(item.get("flavor_id", "")), 0.0),
            }
            for item in affect_summary.active_items
        ]
        pending_count = self._count_needs_approval_readonly(now_ts=now_ts)
        return {
            "activity_mode": st.activity_mode,
            "levels": {
                "energy": round(float(st.energy), 2),
                "satiety": round(float(st.satiety), 2),
                "mood": round(float(st.mood), 2),
                "mood_fast": round(float(st.mood_fast), 2),
                "mood_slow": round(float(st.mood_slow), 2),
                "social_battery": round(float(st.social_battery), 2),
            },
            "affect": {
                "enabled": affect_summary.enabled,
                "has_active": affect_summary.has_active,
                "dominant_polarity": affect_summary.dominant_polarity,
                "is_moderate_negative": affect_summary.is_moderate_negative,
                "active_items": active_items_out,
                "last_turn_closed_cleanly": affect_summary.last_turn_closed_cleanly,
                "offline_gap_detected": affect_summary.offline_gap_detected,
            },
            "wake_state": wake_state,
            "pending_approval_count": pending_count,
            "updated_at": now_ts,
        }

    def get_desktop_dashboard_payload(self) -> Mapping[str, Any]:
        now_ts = int(time.time())
        st = self.state_engine.advance_time(now_ts, persist=False, update_last_active=False)
        lifecycle = self.runtime_ctx.lifecycle
        affect_summary = self.state_engine.get_affect_readonly_summary(
            now_ts=now_ts,
            enabled=bool(self.cfg.enable_affect_flavors),
            offline_gap_detected=bool(lifecycle.offline_gap_detected),
        )

        notes_out: list[dict[str, Any]] = []
        living = getattr(self.memory, "living", None)
        if living is not None:
            session_ids: list[SessionId] = [DESKTOP_OWNER_SESSION_ID]
            canonical = self.canonical_owner_user_id
            if canonical and canonical != DESKTOP_OWNER_USER_ID:
                canonical_dm = make_dm_session_id_for_user(canonical)
                if canonical_dm not in session_ids:
                    session_ids.append(canonical_dm)
            seen_note_ids: set[int] = set()
            for sid in session_ids:
                for note in living.get_active_prospective_notes(sid, now_ts=now_ts):
                    if note.id in seen_note_ids:
                        continue
                    seen_note_ids.add(note.id)
                    notes_out.append(
                        {
                            "id": int(note.id),
                            "content": str(note.content or "")[:80],
                            "topic_hint": str(note.topic_hint or "")[:48],
                            "expires_at": note.expires_at,
                        }
                    )
                    if len(notes_out) >= 5:
                        break
                if len(notes_out) >= 5:
                    break

        public_risk = self.memory.runtime_state.get_state(
            make_risk_global_session_id(BILI_PLATFORM_NAME)
        )
        if public_risk is not None:
            breaker_until = int(getattr(public_risk, "breaker_open_until_ts", 0) or 0)
            cooldown_until = int(getattr(public_risk, "cooldown_until_ts", 0) or 0)
            risk_payload: dict[str, Any] = {
                "status": (
                    "breaker_open"
                    if breaker_until > now_ts
                    else ("cooldown" if cooldown_until > now_ts else "normal")
                ),
                "breaker_remaining_sec": max(0, breaker_until - now_ts),
                "cooldown_remaining_sec": max(0, cooldown_until - now_ts),
                "consecutive_failures": int(getattr(public_risk, "consecutive_failures", 0) or 0),
                "daily_quota_used": int(getattr(public_risk, "daily_quota_used", 0) or 0),
                "last_trip_reason": str(getattr(public_risk, "last_trip_reason", "") or ""),
            }
        else:
            risk_payload = {
                "status": "normal",
                "breaker_remaining_sec": 0,
                "cooldown_remaining_sec": 0,
                "consecutive_failures": 0,
                "daily_quota_used": 0,
                "last_trip_reason": "",
            }

        aws_summary = self.auto_web_search.get_status_summary()
        return {
            "mood_baseline": {
                "activity_mode": st.activity_mode,
                "mood": round(float(st.mood), 2),
                "mood_slow": round(float(st.mood_slow), 2),
                "mood_fast": round(float(st.mood_fast), 2),
                "energy": round(float(st.energy), 2),
                "social_battery": round(float(st.social_battery), 2),
                "satiety": round(float(st.satiety), 2),
                "satiety_label": self.state_engine.get_satiety_label(st.satiety),
                "last_food": st.last_food,
                "last_fed_at": int(st.last_fed_at),
                "owner_signal_note": st.owner_signal_note or "",
            },
            "affect_flavors": {
                "enabled": affect_summary.enabled,
                "has_active": affect_summary.has_active,
                "dominant_polarity": affect_summary.dominant_polarity,
                "is_moderate_negative": affect_summary.is_moderate_negative,
                "last_turn_closed_cleanly": affect_summary.last_turn_closed_cleanly,
                "offline_gap_detected": affect_summary.offline_gap_detected,
                "active_items": [dict(item) for item in affect_summary.active_items],
            },
            "prospective_notes": notes_out,
            "memory_approval": {
                "needs_approval_count": self._count_needs_approval_readonly(now_ts=now_ts),
                "pending_candidates_count": self._count_pending_candidates_readonly(now_ts=now_ts),
            },
            "governance": {
                "public_risk": risk_payload,
                "token_budget": dict(self.get_desktop_token_budget_payload()),
                "adaptive_thinking_enabled": bool(self.cfg.enable_adaptive_thinking),
                "base_thinking_level": str(self.cfg.gemini_thinking_level or "low"),
                "auto_web_search": {
                    "enabled": bool(aws_summary.get("enabled", False)),
                    "supported": bool(aws_summary.get("supported", False)),
                },
            },
            "updated_at": now_ts,
        }

    def get_desktop_token_budget_payload(self) -> Mapping[str, Any]:
        daily_usage = self.llm.token_budget.get_daily_usage()
        used = int(daily_usage.used_tokens) if daily_usage is not None else 0
        reserved = int(daily_usage.reserved_tokens) if daily_usage is not None else 0
        daily_limit = int(self.cfg.token_budget_daily_limit or 0)
        owner_reserve = int(self.cfg.token_budget_owner_reserve or 0)
        remaining = max(0, daily_limit - used - reserved) if daily_limit > 0 else 0
        utilization = round((used + reserved) / daily_limit, 4) if daily_limit > 0 else 0.0
        return {
            "enabled": bool(self.cfg.token_budget_config_valid and daily_limit > 0),
            "used_tokens": used,
            "reserved_tokens": reserved,
            "daily_limit": daily_limit,
            "owner_reserve": owner_reserve,
            "remaining_tokens": remaining,
            "utilization_ratio": utilization,
        }

    def get_desktop_provider_health_payload(self) -> Mapping[str, Any]:
        router = self.llm.router
        primary_name = router.primary_name
        fallback_name = router.fallback_name or ""
        providers = [primary_name] + ([fallback_name] if fallback_name else [])
        circuits: list[dict[str, Any]] = []
        any_open = False
        for pname in providers:
            for cap in ProviderCapability:
                snap = router.get_circuit_state(pname, cap)
                if snap.state is CircuitState.OPEN:
                    any_open = True
                circuits.append(
                    {
                        "provider": snap.provider,
                        "capability": snap.capability,
                        "state": snap.state.value,
                        "consecutive_failures": int(snap.consecutive_failures),
                        "probe_in_flight": bool(snap.probe_in_flight),
                    }
                )
        last_event = self.llm.error_reporter.last_event
        return {
            "primary_provider": primary_name,
            "fallback_provider": fallback_name,
            "active_provider": primary_name,
            "healthy": not any_open,
            "any_circuit_open": any_open,
            "circuits": circuits,
            "total_llm_errors": int(self.llm.error_reporter.total_errors),
            "last_error_category": (last_event.category if last_event is not None else ""),
        }

    def get_desktop_micro_state_inputs(self) -> Mapping[str, Any]:
        now_ts = int(time.time())
        st = self.state_engine.advance_time(now_ts, persist=False, update_last_active=False)
        lifecycle = self.runtime_ctx.lifecycle
        affect_summary = self.state_engine.get_affect_readonly_summary(
            now_ts=now_ts,
            enabled=bool(self.cfg.enable_affect_flavors),
            offline_gap_detected=bool(lifecycle.offline_gap_detected),
        )
        first_item = affect_summary.active_items[0] if affect_summary.active_items else None
        return {
            "activity_mode": st.activity_mode,
            "energy": round(float(st.energy), 2),
            "satiety": round(float(st.satiety), 2),
            "affect_flavor_id": (str(first_item.get("flavor_id", "")) if first_item else ""),
            "affect_stage": (str(first_item.get("stage", "")) if first_item else ""),
            "is_awake_recently": bool(lifecycle.peek_wake_hint()),
            "pending_approval_count": self._count_needs_approval_readonly(now_ts=now_ts),
            "background_activity": "none",
            "expression_avatar_motion": "",
        }

    def get_desktop_doctor_summary(self) -> Mapping[str, Any]:
        """仅依赖 `core/` 执行 100% 只读零写盘诊断摘要（严禁导入 `tools/`）。"""
        now_ts = int(time.time())
        checks: list[DoctorCheckResult] = []

        # 1. config
        if not self.cfg.token_budget_config_valid:
            checks.append(
                DoctorCheckResult(
                    name="config",
                    status=DoctorStatus.FAIL,
                    error_category="token_budget_invalid",
                    advice="ensure TOKEN_BUDGET_DAILY_LIMIT >= TOKEN_BUDGET_OWNER_RESERVE",
                )
            )
        elif self.cfg.llm_provider == "openai_compat" and (
            not self.cfg.openai_compat_base_url or not self.cfg.openai_compat_api_key
        ):
            checks.append(
                DoctorCheckResult(
                    name="config",
                    status=DoctorStatus.WARN,
                    error_category="openai_compat_incomplete",
                    advice="configure OPENAI_COMPAT_BASE_URL and OPENAI_COMPAT_API_KEY",
                )
            )
        elif self.cfg.llm_provider != "openai_compat" and (
            not self.cfg.gemini_api_key or self.cfg.gemini_api_key == "your_gemini_api_key_here"
        ):
            checks.append(
                DoctorCheckResult(
                    name="config",
                    status=DoctorStatus.WARN,
                    error_category="llm_api_key_missing",
                    advice="configure active LLM provider API key",
                )
            )
        else:
            checks.append(DoctorCheckResult(name="config", status=DoctorStatus.PASS))

        # 2. paths (readonly stat only, zero disk writes)
        dir_snaps = (
            inspect_path_readonly(self.cfg.runtime_dir),
            inspect_path_readonly(self.cfg.logs_dir),
            inspect_path_readonly(self.instance_dir),
        )
        if any(s.exists and not s.is_dir for s in dir_snaps):
            checks.append(
                DoctorCheckResult(
                    name="paths",
                    status=DoctorStatus.FAIL,
                    error_category="path_not_directory",
                    advice="ensure runtime, logs, and instance paths are directories",
                )
            )
        elif any(s.exists and (not s.readable or not s.writable) for s in dir_snaps):
            checks.append(
                DoctorCheckResult(
                    name="paths",
                    status=DoctorStatus.FAIL,
                    error_category="path_not_writable",
                    advice="verify read and write permissions on runtime and instance directories",
                )
            )
        else:
            checks.append(DoctorCheckResult(name="paths", status=DoctorStatus.PASS))

        # 3. sqlite_schema (readonly SELECT on existing db)
        try:
            with self.memory.db.lock:
                ver_row = self.memory.db.conn.execute(
                    "SELECT MAX(version) FROM schema_version"
                ).fetchone()
                cols = {
                    str(r[1])
                    for r in self.memory.db.conn.execute(
                        "PRAGMA table_info(global_state)"
                    ).fetchall()
                }
            current_ver = int(ver_row[0]) if ver_row and ver_row[0] is not None else 0
            if (
                current_ver < MINIMUM_SUPPORTED_SCHEMA_VERSION
                or current_ver > LATEST_SCHEMA_VERSION
            ):
                checks.append(
                    DoctorCheckResult(
                        name="sqlite_schema",
                        status=DoctorStatus.FAIL,
                        error_category="schema_version_unsupported",
                        advice="verify database schema version compatibility",
                    )
                )
            elif "affect_flavors_json" not in cols:
                checks.append(
                    DoctorCheckResult(
                        name="sqlite_schema",
                        status=DoctorStatus.FAIL,
                        error_category="schema_columns_incomplete",
                        advice="missing affect_flavors_json column in global_state",
                    )
                )
            else:
                checks.append(DoctorCheckResult(name="sqlite_schema", status=DoctorStatus.PASS))
        except Exception:
            checks.append(
                DoctorCheckResult(
                    name="sqlite_schema",
                    status=DoctorStatus.FAIL,
                    error_category="sqlite_inspect_failed",
                    advice="inspect local SQLite database integrity",
                )
            )

        # 4. token_budget
        budget = self.get_desktop_token_budget_payload()
        if not self.cfg.token_budget_config_valid:
            checks.append(
                DoctorCheckResult(
                    name="token_budget",
                    status=DoctorStatus.FAIL,
                    error_category="token_budget_invalid",
                    advice="fix TOKEN_BUDGET_DAILY_LIMIT and TOKEN_BUDGET_OWNER_RESERVE",
                )
            )
        elif budget.get("daily_limit", 0) > 0 and budget.get("remaining_tokens", 0) <= 0:
            checks.append(
                DoctorCheckResult(
                    name="token_budget",
                    status=DoctorStatus.WARN,
                    error_category="token_budget_exhausted",
                    advice="daily local token budget reached limit",
                )
            )
        else:
            checks.append(DoctorCheckResult(name="token_budget", status=DoctorStatus.PASS))

        # 5. provider_health
        prov = self.get_desktop_provider_health_payload()
        if prov.get("any_circuit_open"):
            checks.append(
                DoctorCheckResult(
                    name="provider_health",
                    status=DoctorStatus.WARN,
                    error_category="provider_circuit_open",
                    advice="one or more provider capability circuits are open",
                )
            )
        else:
            checks.append(DoctorCheckResult(name="provider_health", status=DoctorStatus.PASS))

        # 6. local_perception
        if not self.cfg.enable_local_perception:
            checks.append(DoctorCheckResult(name="local_perception", status=DoctorStatus.SKIPPED))
        else:
            checks.append(DoctorCheckResult(name="local_perception", status=DoctorStatus.PASS))

        # 7. risk_state
        public_risk = self.memory.runtime_state.get_state(
            make_risk_global_session_id(BILI_PLATFORM_NAME)
        )
        breaker_until = (
            int(getattr(public_risk, "breaker_open_until_ts", 0) or 0)
            if public_risk is not None
            else 0
        )
        if breaker_until > now_ts:
            checks.append(
                DoctorCheckResult(
                    name="risk_state",
                    status=DoctorStatus.WARN,
                    error_category="public_risk_breaker_open",
                    advice="public channel risk circuit breaker is active",
                )
            )
        else:
            checks.append(DoctorCheckResult(name="risk_state", status=DoctorStatus.PASS))

        # 8. desktop_bridge
        try:
            validate_desktop_bridge_host(self.cfg.desktop_bridge_host)
            checks.append(DoctorCheckResult(name="desktop_bridge", status=DoctorStatus.PASS))
        except ValueError:
            checks.append(
                DoctorCheckResult(
                    name="desktop_bridge",
                    status=DoctorStatus.FAIL,
                    error_category="desktop_bridge_non_loopback",
                    advice="bind desktop bridge exclusively to 127.0.0.1 or localhost",
                )
            )

        report = DoctorReport(mode=DoctorMode.OFFLINE, checks=tuple(checks))
        payload = report.to_dict()
        payload["checked_at"] = now_ts
        return payload

    def feed_pet(
        self,
        food_name: str | None = None,
        *,
        feeder_user_id: UserId | None = None,
    ) -> Mapping[str, Any]:
        del feeder_user_id
        chosen = (food_name or "").strip()
        if not chosen:
            entries = self.foods.load_entries()
            chosen = entries[0].name if entries else "小鱼干"
        return self._feed_bot_callback(chosen, DESKTOP_OWNER_SESSION_ID)

    def record_desktop_touch(
        self,
        *,
        zone: str,
        gesture: str,
        now_ts: int | None = None,
    ) -> Mapping[str, Any]:
        norm_zone = str(zone or "").strip().lower()
        norm_gesture = str(gesture or "").strip().lower()
        if norm_zone not in _DESKTOP_TOUCH_ZONES:
            raise ValueError(f"非法的 touch zone: {zone!r}")
        if norm_gesture not in _DESKTOP_TOUCH_GESTURES:
            raise ValueError(f"非法的 touch gesture: {gesture!r}")

        ts = int(now_ts) if now_ts is not None else int(time.time())
        cooldown = max(1, int(self.cfg.desktop_touch_cooldown_seconds))
        st = self.state_engine.advance_time(ts, persist=False, update_last_active=False)
        if st.activity_mode == "休眠":
            return {
                "accepted": False,
                "reason": "sleeping",
                "zone": norm_zone,
                "gesture": norm_gesture,
                "cooldown_seconds": cooldown,
                "cooldown_remaining_seconds": 0,
                "affect_updated": False,
                "pose_hint": "act_nap",
            }
        if self._last_desktop_touch_ts > 0 and (ts - self._last_desktop_touch_ts) < cooldown:
            remaining = cooldown - (ts - self._last_desktop_touch_ts)
            return {
                "accepted": False,
                "reason": "cooldown",
                "zone": norm_zone,
                "gesture": norm_gesture,
                "cooldown_seconds": cooldown,
                "cooldown_remaining_seconds": remaining,
                "affect_updated": False,
                "pose_hint": "idle",
            }

        self._last_desktop_touch_ts = ts
        affect_updated = False
        pose_hint = "click_wave"
        if norm_zone == "head" and norm_gesture == "stroke":
            flavor_id, delta, pose_hint = "warm_cozy", 0.22, "play_pet_cat"
        elif norm_zone == "cheek":
            flavor_id, delta, pose_hint = "flustered", 0.18, "click_shy"
        elif norm_gesture == "double_tap":
            flavor_id, delta, pose_hint = "joy_smug", 0.18, "click_tickle"
        elif norm_zone == "body":
            flavor_id, delta, pose_hint = "warm_cozy", 0.16, "click_tickle"
        else:
            flavor_id, delta, pose_hint = "warm_cozy", 0.16, "click_wave"

        if self.cfg.enable_affect_flavors:
            try:
                current_affect = self.state_engine.get_affect_flavors()
                next_affect = apply_affect_stimuli(
                    current_affect,
                    (
                        AffectStimulus(
                            flavor_id=flavor_id,
                            delta=delta,
                            target_scope="owner",
                            confidence=1.0,
                            source="desktop_touch",
                            is_soothing=True,
                        ),
                    ),
                    now_ts=ts,
                    offline_gap_detected=self.runtime_ctx.lifecycle.offline_gap_detected,
                    habituation_window_seconds=self.cfg.affect_flavors_habituation_window_seconds,
                    low_confidence_threshold=self.cfg.affect_flavors_low_confidence_threshold,
                    is_owner_turn=True,
                )
                affect_updated = self.state_engine.save_affect_flavors(next_affect)
            except Exception as exc:
                logger.debug("桌宠物理抚摸更新情绪味道失败（已静默降级）: %s", exc)

        return {
            "accepted": True,
            "reason": "",
            "zone": norm_zone,
            "gesture": norm_gesture,
            "cooldown_seconds": cooldown,
            "cooldown_remaining_seconds": 0,
            "affect_updated": affect_updated,
            "pose_hint": pose_hint,
        }

    def list_pending_memory_candidates(self, *, limit: int = 20) -> Sequence[Mapping[str, Any]]:
        clamped_limit = max(1, min(int(limit), MAX_NEEDS_APPROVAL_CANDIDATES))
        ts = int(time.time())
        living = self.memory.living
        candidates = living.list_needs_approval_candidates(
            limit=clamped_limit,
            now_ts=ts,
            lazy_expire=False,
        )
        if not candidates:
            return ()
        meta_map = living.get_candidate_meta_map([c.id for c in candidates])
        items: list[dict[str, Any]] = []
        for cand in candidates:
            meta = meta_map.get(cand.id)
            source_kind = (
                meta.source_kind.value if meta is not None else CandidateSourceKind.INFERRED.value
            )
            conflict_status = (
                meta.conflict_status.value
                if meta is not None
                else CandidateConflictStatus.NONE.value
            )
            conflict_targets = list(meta.conflict_target_ids) if meta is not None else []
            items.append(
                {
                    "candidate_id": int(cand.id),
                    "category": str(cand.category or "general"),
                    "summary": str(cand.content or ""),
                    "source_kind": source_kind,
                    "confidence": float(cand.confidence),
                    "conflict_status": conflict_status,
                    "conflict_target_ids": conflict_targets,
                    "evidence_count": int(cand.evidence_count),
                    "created_at": int(cand.created_at),
                    "expires_at": cand.expires_at,
                }
            )
        return tuple(items)

    def approve_memory_candidate(
        self,
        candidate_id: int,
        *,
        operator_user_id: UserId | None = None,
    ) -> Mapping[str, Any]:
        del operator_user_id
        if (
            isinstance(candidate_id, bool)
            or not isinstance(candidate_id, int)
            or candidate_id <= 0
            or candidate_id > _MAX_SQLITE_INT64
        ):
            return {
                "ok": False,
                "action": "approve",
                "candidate_id": 0,
                "result": "invalid_id",
                "deep_memory_id": None,
            }

        ts = int(time.time())
        living = self.memory.living
        candidate = living.get_candidate(candidate_id)
        if candidate is None:
            logger.info(
                "desktop_memory_approval action=approve candidate_id=%d result=not_found",
                candidate_id,
            )
            return {
                "ok": False,
                "action": "approve",
                "candidate_id": candidate_id,
                "result": "not_found",
                "deep_memory_id": None,
            }

        prev_status = candidate.status
        if prev_status != "needs_approval":
            status_map = {
                "promoted": "already_promoted",
                "rejected": "already_rejected",
                "expired": "already_expired",
                "pending": "not_ready_pending",
            }
            result_code = status_map.get(prev_status, "not_eligible")
            logger.info(
                "desktop_memory_approval action=approve candidate_id=%d prev=%s result=%s",
                candidate_id,
                prev_status,
                result_code,
            )
            return {
                "ok": False,
                "action": "approve",
                "candidate_id": candidate_id,
                "result": result_code,
                "deep_memory_id": None,
            }

        deep_id = living.promote_candidate_to_deep_memory(candidate_id, now_ts=ts)
        if deep_id is not None:
            logger.info(
                "desktop_memory_approval action=approve candidate_id=%d result=approved deep_id=%d",
                candidate_id,
                deep_id,
            )
            return {
                "ok": True,
                "action": "approve",
                "candidate_id": candidate_id,
                "result": "approved",
                "deep_memory_id": int(deep_id),
            }

        refreshed = living.get_candidate(candidate_id)
        refreshed_status = refreshed.status if refreshed is not None else "none"
        result_code = (
            "expired"
            if refreshed_status == "expired"
            else (
                "rejected_ineligible"
                if refreshed_status == "rejected"
                else ("already_promoted" if refreshed_status == "promoted" else "not_eligible")
            )
        )
        logger.info(
            "desktop_memory_approval action=approve candidate_id=%d prev=%s result=%s",
            candidate_id,
            prev_status,
            result_code,
        )
        return {
            "ok": False,
            "action": "approve",
            "candidate_id": candidate_id,
            "result": result_code,
            "deep_memory_id": None,
        }

    def reject_memory_candidate(
        self,
        candidate_id: int,
        *,
        operator_user_id: UserId | None = None,
    ) -> Mapping[str, Any]:
        del operator_user_id
        if (
            isinstance(candidate_id, bool)
            or not isinstance(candidate_id, int)
            or candidate_id <= 0
            or candidate_id > _MAX_SQLITE_INT64
        ):
            return {
                "ok": False,
                "action": "reject",
                "candidate_id": 0,
                "result": "invalid_id",
                "tombstone_written": False,
            }

        living = self.memory.living
        # 在共享 SQLite 可重入锁内原子校验状态、过期与拒绝落墓碑，消除过期候选被误落墓碑的 TOCTOU 窗口
        with self.memory.db.lock:
            ts = int(time.time())
            candidate = living.get_candidate(candidate_id)
            if candidate is None:
                logger.info(
                    "desktop_memory_approval action=reject candidate_id=%d result=not_found",
                    candidate_id,
                )
                return {
                    "ok": False,
                    "action": "reject",
                    "candidate_id": candidate_id,
                    "result": "not_found",
                    "tombstone_written": False,
                }

            prev_status = candidate.status
            if prev_status != "needs_approval":
                status_map = {
                    "rejected": "already_rejected",
                    "promoted": "already_promoted",
                    "expired": "already_expired",
                    "pending": "not_ready_pending",
                }
                result_code = status_map.get(prev_status, "not_eligible")
                logger.info(
                    "desktop_memory_approval action=reject candidate_id=%d prev=%s result=%s",
                    candidate_id,
                    prev_status,
                    result_code,
                )
                return {
                    "ok": False,
                    "action": "reject",
                    "candidate_id": candidate_id,
                    "result": result_code,
                    "tombstone_written": False,
                }

            if candidate.expires_at is not None and candidate.expires_at <= ts:
                living.update_candidate_status(candidate_id, "expired", now_ts=ts)
                logger.info(
                    "desktop_memory_approval action=reject candidate_id=%d prev=%s result=expired",
                    candidate_id,
                    prev_status,
                )
                return {
                    "ok": False,
                    "action": "reject",
                    "candidate_id": candidate_id,
                    "result": "expired",
                    "tombstone_written": False,
                }

            outcome = living.reject_candidate(
                candidate_id,
                write_tombstone=True,
                deleted_by="desktop_owner",
                reason="owner_rejected",
                now_ts=ts,
            )

        ok = outcome == "rejected"
        logger.info(
            "desktop_memory_approval action=reject candidate_id=%d prev=%s result=%s",
            candidate_id,
            prev_status,
            outcome,
        )
        return {
            "ok": ok,
            "action": "reject",
            "candidate_id": candidate_id,
            "result": outcome,
            "tombstone_written": ok,
        }

    async def _try_execute_tool_calls(
        self,
        *,
        adapter: ChannelAdapter,
        reply_result: ChatReplyResult,
        items: list[_PendingMessageItem],
        current_content: str,
        is_direct: bool,
        is_private: bool,
        is_followup: bool,
        has_images: bool,
        started_at: float,
        turn_id: str = "",
    ) -> bool:
        if not reply_result.tool_calls:
            return False
        await self._trigger_policy.wait_reply_delay(started_at, is_followup=is_followup)
        last_item = items[-1]
        burst_at_uids = [uid for it in items for uid in it.at_user_ids]
        filtered_target_uids = tuple(
            dict.fromkeys(uid for uid in burst_at_uids if uid and uid != last_item.self_id)
        )
        scope = SessionScope(
            platform=last_item.platform,
            session_id=last_item.session_id,
            target_id=last_item.target_id,
            is_private=is_private,
            is_public_channel=bool(adapter.capabilities.is_public_channel),
        )
        channel_profile = derive_channel_profile(adapter.capabilities, scope)
        effective_turn_id = str(turn_id or "").strip() or uuid.uuid4().hex
        fallback_comment, _ = extract_sticker_tag(
            reply_result.text, [], sticker_manager=self.stickers
        )
        tool_ctx = self._build_action_context(
            adapter,
            platform=last_item.platform,
            session_id=last_item.session_id,
            target_id=last_item.target_id,
            user_id=last_item.user_id,
            self_id=last_item.self_id,
            text=current_content,
            is_private=is_private,
            at_user_ids=burst_at_uids,
            is_at_bot=is_direct,
            has_images=has_images,
            is_direct_signal=is_direct,
        )
        handled = False
        for idx, call in enumerate(reply_result.tool_calls[:MAX_TOOL_ROUNDS]):
            request = self.execution_guard.build_request(
                tool_name=call.name,
                args=call.args,
                scope=scope,
                channel_profile=channel_profile,
                actor_user_id=last_item.user_id,
                target_session_id=last_item.session_id,
                target_user_ids=filtered_target_uids,
            )
            try:
                exec_result = await asyncio.wait_for(
                    self.execution_guard.execute(
                        request,
                        executor=self.actions,
                        ctx=tool_ctx,
                        fallback_text=(fallback_comment if idx == 0 else ""),
                        turn_id=effective_turn_id,
                        self_id=last_item.self_id,
                    ),
                    timeout=8.0,
                )
            except TimeoutError:
                logger.warning(
                    "[%s] Function Calling 工具 %s 超时，静默降级", last_item.session_id, call.name
                )
                continue
            if not exec_result.ok or not isinstance(exec_result.value, dict):
                logger.warning(
                    "[%s] Function Calling 工具 %s 未通过门禁或执行失败 (reason=%s)，静默降级",
                    last_item.session_id,
                    call.name,
                    exec_result.error or "denied",
                )
                continue
            if exec_result.value.get("ok"):
                handled = True
        return handled

    async def start_background_services(self) -> None:
        """校验配置、执行启动离线追赶、启动 45s 短睡探针与后台定时调度循环。"""
        for warn in self.cfg.validate():
            logger.warning(warn)
        await self._learning_scheduler.bootstrap_lifecycle_on_startup()
        self._lifecycle_bootstrapped = True
        self._spawn_task(self.skills.startup_all())
        if self._wake_probe_task is None or self._wake_probe_task.done():
            self._wake_probe_stop_event = asyncio.Event()
            self._wake_probe_task = self._spawn_task(
                self._learning_scheduler.wake_probe_loop(stop_event=self._wake_probe_stop_event)
            )
        if (
            self.runtime_ctx.learning_loop_task is None
            or self.runtime_ctx.learning_loop_task.done()
        ):
            self.runtime_ctx.learning_loop_task = self._spawn_task(self._learning_loop())
            logger.info(
                "已启动后台定时调度循环（心跳间隔=%.0fs，长期学习=%s，自主刷B站=%s，兴趣=%s，夜间反思=%s@%02d:00，周度漂移=%s，自我知识库=%s）",
                self.cfg.learning_tick_seconds,
                self.cfg.enable_auto_learning_loop,
                self.cfg.enable_bili_auto_browse,
                self.cfg.enable_interest_evolution,
                self.cfg.enable_daily_reflection,
                self.cfg.reflection_trigger_hour,
                self.cfg.enable_weekly_drift_check,
                self.cfg.enable_self_knowledge_maintenance,
            )

    async def run_proactive_tick(
        self,
        *,
        now_ts: int | None = None,
        local_hour: int | None = None,
        min_interval_seconds: int = 3600,
    ) -> list[ProactiveDecision]:
        return await self._learning_scheduler.run_proactive_tick(
            now_ts=now_ts,
            local_hour=local_hour,
            min_interval_seconds=min_interval_seconds,
        )

    async def _maybe_comment_on_bili_browse(self, report: Any) -> Any:
        """将成功的自主浏览结果交给 B 站专用适配器。"""
        adapter = self.runtime_ctx.adapters.get(BILI_PLATFORM_NAME)
        callback = getattr(adapter, "maybe_comment_on_browsed_video", None)
        if callback is None:
            return None
        result = callback(report)
        return await result if inspect.isawaitable(result) else result

    async def run_learning_tick(self, now_ts: int | None = None) -> dict[str, Any]:
        return await self._learning_scheduler.run_learning_tick(now_ts=now_ts)

    @property
    def video_watcher(self) -> VideoWatcherSkill | None:
        """返回由装配层注入的公开视频技能端口。"""
        return self._video_watcher_skill

    async def run_bili_auto_browse_tick(
        self,
        *,
        now_ts: int | None = None,
        local_hour: int | None = None,
        force: bool = False,
    ) -> Any:
        return await self._learning_scheduler.run_bili_auto_browse_tick(
            now_ts=now_ts,
            local_hour=local_hour,
            force=force,
        )

    async def _learning_loop(self) -> None:
        await self._learning_scheduler.learning_loop()

    # === 统一入站分发入口 ===
    async def handle_incoming(self, msg: IncomingMessage, adapter: ChannelAdapter) -> None:
        """全平台统一入站消息入口。"""
        self.register_adapter(adapter)
        if self.cfg.reload_if_changed():
            self._sync_reloaded_config()

        if msg.user_id == msg.self_id:
            return
        if self._is_duplicate_event_message(msg.session_id, msg.message_id):
            return
        if not msg.display_content and not msg.image_urls:
            return

        if msg.is_private:
            await self._handle_private_incoming(msg, adapter)
        else:
            await self._handle_group_incoming(msg, adapter)

    async def _handle_group_incoming(self, msg: IncomingMessage, adapter: ChannelAdapter) -> None:
        await self._trigger_policy.handle_group_incoming(msg, adapter)

    async def _on_debouncer_flush(
        self,
        session_id: SessionId,
        items: list[_PendingMessageItem],
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._active_flush_tasks_by_session.setdefault(session_id, set()).add(task)
        try:
            await self._reply_pipeline.flush_burst(session_id, items)
        finally:
            if task is not None:
                bucket = self._active_flush_tasks_by_session.get(session_id)
                if bucket is not None:
                    bucket.discard(task)
                    if not bucket:
                        self._active_flush_tasks_by_session.pop(session_id, None)

    async def _handle_private_incoming(self, msg: IncomingMessage, adapter: ChannelAdapter) -> None:
        await dispatch_private_message(self, msg, adapter, runtime_ctx=self.runtime_ctx)
        if msg.platform == DESKTOP_PLATFORM:
            pending_items: list[_PendingMessageItem] = []
            if self.debouncer.has_pending(msg.session_id):
                pending_items = self.debouncer.peek_items(msg.session_id)
                self.debouncer.clear_session(msg.session_id)
            if pending_items:
                await self._reply_pipeline.flush_burst(msg.session_id, pending_items)
            else:
                # 当 delay <= 0 时 debouncer 已立即调度 _on_debouncer_flush 任务；
                # 让出一次事件循环确保登记，仅等待本会话的在途 flush，绝不阻塞于其他会话。
                await asyncio.sleep(0)
                session_tasks = list(self._active_flush_tasks_by_session.get(msg.session_id, ()))
                if session_tasks:
                    await asyncio.gather(*session_tasks, return_exceptions=True)

    async def shutdown(self) -> None:
        """优雅释放大脑所有后台任务、HTTP 连接、技能句柄与 SQLite 数据库。"""
        if self._wake_probe_stop_event is not None:
            self._wake_probe_stop_event.set()
        await self.debouncer.cancel_all()
        await self.llm.error_reporter.flush_pending_notifications()
        await self._runtime.cancel_background_tasks()
        self._wake_probe_task = None
        if self._lifecycle_bootstrapped:
            self.runtime_ctx.lifecycle.persist_heartbeat(
                self.runtime_ctx.scheduler_state_repo,
                now_ts=int(time.time()),
                force=True,
            )
        await self.local_perception.aclose()
        await self.llm.aclose()
        await self.http_client.aclose()
        await self.skills.shutdown_all()
        self.memory.close()
        logger.info("%s 大脑已安全关闭，memory.db 已保存。", self.cfg.bot_name)
