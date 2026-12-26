"""机器人核心大脑（全平台共用，基于命名空间会话/用户 ID 与可插拔技能架构）。

统一接收来自任意外设适配器的标准化消息，完成指令路由、记忆持久化、上下文注意力筛选、
主人全局记忆注入、可插拔领域技能检索、多模态对话与多气泡拟人回复，不依赖任何特定平台协议或特定游戏硬编码。
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from actions import (
    ActionContext,
    ActionRegistry,
    FeedBotAction,
    KeywordStickerAction,
    MemoryRecallAction,
    RepeatPlusOneAction,
)
from core.changelog_tool import ChangelogManager
from core.commands import CommandContext, CommandHandler
from core.config import Settings
from core.content_assets import (
    CatchphraseManager,
    FoodLexiconManager,
    MemeManager,
    PersonaLoreManager,
    StickerManager,
    extract_sticker_tag,
)
from core.context_attention import AttentionKeywordManager, ContextAttentionEngine
from core.identifiers import (
    ExternalMessageId,
    ExternalMessageIdInput,
    SessionId,
    UserId,
    extract_platform,
    extract_raw_id,
    is_owner_dm,
    normalize_external_message_id,
    normalize_user_id,
)
from core.knowledge import KnowledgeBase, KnowledgeMaintainer
from core.learning_scheduler import LearningScheduler
from core.listening_window import GroupListeningWindowManager
from core.llm import MAX_TOOL_ROUNDS, ChatReplyResult, GeminiLLM
from core.llm_error_reporter import LLMErrorEvent
from core.media import PreparedImage, download_and_prepare_images
from core.memory import MemoryStore, StoredMessage
from core.owner_memory import OwnerMemoryService
from core.pacing import (
    BotPeerBreaker,
    DynamicInterjectionTracker,
    GroupCooldown,
    MessageDebouncer,
)
from core.persona import (
    DialogueCueRenderer,
    InstanceManager,
    InterestService,
    LifecycleScheduler,
    PhysicalSignal,
    ProactiveDecision,
    ReflectionService,
    SealedSnapshot,
    StateEngine,
)
from core.profile_growth import ProfileGrowthService
from core.protocol import IncomingMessage, PlatformAdapter
from core.reply_pipeline import ReplyPipeline, _BurstSummary, _PendingMessageItem
from core.trigger_policy import TriggerPolicy, _TriggerDecision
from skills import SkillRegistry, StarCitizenGuideSkill, VideoWatcherSkill

logger = logging.getLogger("jiqimao.brain")

# === 运行时缓存与拟人交互常数 ===
_MAX_BURST_ITEMS: int = 5
_HTTP_TIMEOUT_SECONDS: float = 15.0
_BOT_SENT_MSG_CACHE_SIZE: int = 500
_SEEN_EVENT_MSG_CACHE_SIZE: int = 1000
_AUTO_CAPTION_MAX_IMAGES: int = 2


class InstanceNotReadyError(RuntimeError):
    """目标 MUAI 实例尚未封存或迁移，禁止静默退回旧库或空库。"""


class BotBrain:
    """跨平台共用大脑（MUAI v2 唯一主路径），统一管理实例状态、记忆、技能、注意力与互动工具。"""

    def __init__(self, cfg: Settings) -> None:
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
        self.llm = GeminiLLM(cfg)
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
        self.foods = FoodLexiconManager(cfg.foods_path)
        self.persona_lore = PersonaLoreManager(cfg.persona_lore_path)
        self.actions = ActionRegistry()
        self.actions.register(
            KeywordStickerAction(
                rules_path=cfg.keyword_stickers_path,
                stickers=self.stickers,
            )
        )
        if cfg.enable_satiety:
            self.actions.register(
                FeedBotAction(
                    foods=self.foods,
                    stickers=self.stickers,
                    is_enabled=lambda: self.cfg.enable_satiety,
                )
            )
        self.actions.register(RepeatPlusOneAction())
        self.catchphrases = CatchphraseManager(cfg.catchphrases_path)
        self.memes = MemeManager(cfg.memes_path)
        self.changelog = ChangelogManager(cfg.changelog_path)

        # 注册可插拔领域技能（星际公民本地 RAG 攻略技能）
        self.skills = SkillRegistry()
        self._sc_guide_skill = StarCitizenGuideSkill(
            cfg=cfg,
            llm=self.llm,
            memory=self.memory,
            stickers=self.stickers,
        )
        self.skills.register(self._sc_guide_skill)
        self.actions.register(
            MemoryRecallAction(
                memory=self.memory,
                knowledge=self._sc_guide_skill.kb,
                knowledge_maintainer=self.knowledge_maintainer,
                owner_user_ids=cfg.owner_users,
                is_enabled=lambda: self.cfg.enable_memory_pull_tools,
            )
        )

        self.debouncer: MessageDebouncer[_PendingMessageItem] = MessageDebouncer(
            on_flush=self._flush_burst,
            get_delay=lambda: self.cfg.message_debounce_seconds,
            max_items=_MAX_BURST_ITEMS,
        )
        self.http_client = httpx.AsyncClient(
            headers={"User-Agent": f"JiqimaoBot/{self.changelog.get_current_version()}"},
            timeout=_HTTP_TIMEOUT_SECONDS,
        )
        # 注册跨平台视频阅读技能（仅通过 SkillRegistry 接入，不直接 import integrations/bilibili）
        self._video_watcher_skill = VideoWatcherSkill(
            cfg=cfg,
            llm=self.llm,
            memory=self.memory,
            http_client=self.http_client,
        )
        self.skills.register(self._video_watcher_skill)

        # 单一事实源运行时状态（由 BotBrain 持有，三大协作器通过引用共享）
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._adapters: dict[str, PlatformAdapter] = {}
        self._seen_unallowed_groups: set[SessionId] = set()
        self._seen_unallowed_users: set[UserId] = set()
        self._muted_sessions: set[SessionId] = set()
        self._session_locks: dict[SessionId, asyncio.Lock] = {}
        self._bot_sent_msg_ids: deque[ExternalMessageId] = deque(maxlen=_BOT_SENT_MSG_CACHE_SIZE)
        self._seen_event_msg_queue: deque[tuple[SessionId, ExternalMessageId]] = deque(
            maxlen=_SEEN_EVENT_MSG_CACHE_SIZE
        )
        self._seen_event_msg_set: set[tuple[SessionId, ExternalMessageId]] = set()
        self._reply_count: int = 0
        self._cache_hit_count: int = 0
        self._interest_pending_msgs: dict[SessionId, int] = {}
        self._knowledge_pending_msgs: dict[SessionId, int] = {}
        self._learned_video_refs: set[str] = set()
        self._last_interest_decay_ts: int = 0
        self._last_snapshot_ts: int = 0
        self._last_proactive_loop_ts: float = 0.0
        self._last_bili_browse_ts: int = 0
        self._next_bili_browse_interval_sec: float = 0.0
        self._bili_browse_failure_until_ts: int = 0
        self._learning_tick_lock: asyncio.Lock | None = None
        self._learning_loop_task: asyncio.Task[Any] | None = None

        # 装配三大平级协作器
        self._learning_scheduler = LearningScheduler(self)
        self._trigger_policy = TriggerPolicy(self)
        self._reply_pipeline = ReplyPipeline(self)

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
            muted_sessions=self._muted_sessions,
            send_text=self._noop_send_text,
            get_runtime_stats=lambda: (self._reply_count, self._cache_hit_count),
            on_reply_increment=self._inc_reply_count,
            state_engine=self.state_engine,
            instance_id=self.active_instance_id,
            foods=self.foods,
            feed_bot=self._feed_bot_callback,
            on_config_reloaded=self._sync_reloaded_config,
            get_adapter=self._adapters.get,
            trigger_bili_browse=lambda: self.run_bili_auto_browse_tick(force=True),
            notify_owners_text=self.notify_owners_text,
            listening_window=self.listening_window,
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

    def register_adapter(self, adapter: PlatformAdapter) -> None:
        """注册平台外设实例（供后台异常告警等主动私聊通知路由使用）。"""
        plat = (getattr(adapter, "platform_name", "") or "qq").strip().lower() or "qq"
        self._adapters[plat] = adapter

    async def notify_owners_text(self, text: str) -> bool:
        """通过已注册的 QQ（或对应平台）外设向所有主人发送纯文本私聊告警/通知。"""
        if not self.cfg.owner_users or not (text or "").strip():
            return False
        any_sent = False
        for owner_uid in sorted(self.cfg.owner_users):
            plat = extract_platform(owner_uid, default="qq")
            adapter = self._adapters.get(plat) or self._adapters.get("qq")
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
    def kb(self) -> KnowledgeBase:
        """兼容访问内置攻略技能的知识库实例。"""
        return self._sc_guide_skill.kb

    @staticmethod
    async def _noop_send_text(**kwargs: Any) -> ExternalMessageId | None:
        return None

    def _inc_reply_count(self) -> None:
        self._reply_count += 1

    def _is_duplicate_event_message(
        self, session_id: SessionId, message_id: ExternalMessageIdInput
    ) -> bool:
        """按 `(session_id, message_id)` 去重，防止协议端重复推送导致重复回复。"""
        if message_id is None:
            return False
        normalized_message_id = normalize_external_message_id(message_id)
        if normalized_message_id is None:
            return False
        key = (session_id, normalized_message_id)
        if key in self._seen_event_msg_set:
            logger.debug("跳过重复推送的消息 event (session=%s, msg_id=%s)", session_id, normalized_message_id)
            return True
        if len(self._seen_event_msg_queue) == self._seen_event_msg_queue.maxlen:
            oldest = self._seen_event_msg_queue.popleft()
            self._seen_event_msg_set.discard(oldest)
        self._seen_event_msg_queue.append(key)
        self._seen_event_msg_set.add(key)
        return False

    def _get_session_lock(self, session_id: SessionId) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def _spawn_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.exception("后台任务异常: %s", exc)

    def _remember_bot_sent_id(self, msg_id: ExternalMessageIdInput) -> ExternalMessageId | None:
        normalized_message_id = normalize_external_message_id(msg_id)
        if normalized_message_id is not None:
            self._bot_sent_msg_ids.append(normalized_message_id)
        return normalized_message_id

    async def _send_via_adapter_text(
        self,
        adapter: PlatformAdapter,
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
        adapter: PlatformAdapter,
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

    def _roll_available_stickers(self, session_id: SessionId) -> list[str]:
        prob = self.cfg.sticker_reply_probability
        if prob <= 0 or random.random() >= prob:
            return []
        return self.stickers.get_shuffled_candidates(session_id)

    async def _resolve_quoted_message(
        self,
        adapter: PlatformAdapter,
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
                self._cache_hit_count += 1
                captions.append(cached)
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
        if self.cfg.enable_satiety and "feed_bot_ai" not in self.actions.list_tool_names():
            self.actions.register(
                FeedBotAction(
                    foods=self.foods,
                    stickers=self.stickers,
                    is_enabled=lambda: self.cfg.enable_satiety,
                )
            )
        self._seen_unallowed_groups.clear()
        self._seen_unallowed_users.clear()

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
        self._reply_count += 1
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
        return {
            "accepted": res.accepted,
            "rejected_reason": res.rejected_reason,
            "food_name": res.food_name,
            "satiety_before": res.satiety_before,
            "satiety_after": res.satiety_after,
            "satiety_label": res.satiety_label,
            "mood_delta": entry.mood_delta,
            "applied_mood_delta": res.applied_mood_delta,
            "reaction": entry.reaction,
        }

    def _build_action_context(
        self,
        adapter: PlatformAdapter,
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
            command_prefix=self.cfg.command_prefix,
            base_reply_probability=(
                0.0 if is_private else self.cfg.get_reply_probability(session_id)
            ),
            repeat_plus_one_probability=self.cfg.repeat_plus_one_probability,
            send_text=_send_text,
            send_image=_send_image,
            get_session_lock=self._get_session_lock,
            is_muted=lambda sid: sid in self._muted_sessions,
            can_reply=lambda sid, direct: self.cooldown.can_reply(sid, is_direct=direct),
            mark_cooldown=self.cooldown.mark_replied,
            record_reply_sent=self._record_action_reply_sent,
            save_assistant_message=self._save_action_assistant_message,
            resolve_nickname_to_user_id=self.memory.find_user_id_by_nickname,
            feed_bot=self._feed_bot_callback,
            spawn_task=self._spawn_task,
        )

    def _build_owner_memory_context(self, **kwargs: Any) -> str:
        return self._trigger_policy.build_owner_memory_context(**kwargs)

    async def _try_execute_tool_calls(
        self,
        *,
        adapter: PlatformAdapter,
        reply_result: ChatReplyResult,
        items: list[_PendingMessageItem],
        current_content: str,
        is_direct: bool,
        is_private: bool,
        is_followup: bool,
        has_images: bool,
        started_at: float,
    ) -> bool:
        if not reply_result.tool_calls:
            return False
        await self._wait_reply_delay(started_at, is_followup=is_followup)
        last_item = items[-1]
        burst_at_uids = [uid for it in items for uid in it.at_user_ids]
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
            try:
                res = await asyncio.wait_for(
                    self.actions.execute_ai_tool(
                        call.name,
                        call.args,
                        tool_ctx,
                        fallback_text=(fallback_comment if idx == 0 else ""),
                    ),
                    timeout=8.0,
                )
            except TimeoutError:
                logger.warning("[%s] Function Calling 工具 %s 超时，静默降级", last_item.session_id, call.name)
                continue
            if not isinstance(res, dict) or not res:
                logger.warning("[%s] Function Calling 工具 %s 返回空结果，静默降级", last_item.session_id, call.name)
                continue
            if res.get("ok"):
                handled = True
        return handled

    async def start_background_services(self) -> None:
        """校验配置、启动技能后台初始化，并挂载后台定时调度循环（学习/自主探索/主动分享各按独立开关运行）。"""
        for warn in self.cfg.validate():
            logger.warning(warn)
        self._spawn_task(self.skills.startup_all())
        if self._learning_loop_task is None or self._learning_loop_task.done():
            self._learning_loop_task = self._spawn_task(self._learning_loop())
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

    # === 协作器薄转发入口（保持 100% 既有方法名与外部/单测兼容） ===
    @staticmethod
    def _format_desensitized_group_snippet(
        messages: Sequence[StoredMessage],
        *,
        max_lines: int = 25,
    ) -> str:
        return LearningScheduler.format_desensitized_group_snippet(messages, max_lines=max_lines)

    def _record_group_learning_activity(self, session_id: SessionId, display_content: str) -> None:
        self._learning_scheduler.record_group_learning_activity(session_id, display_content)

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

    async def run_learning_tick(self, now_ts: int | None = None) -> dict[str, Any]:
        return await self._learning_scheduler.run_learning_tick(now_ts=now_ts)

    def _build_watched_video_learning_material(self, bvid_ref: str, fallback_summary: str) -> str:
        return self._learning_scheduler.build_watched_video_learning_material(
            bvid_ref, fallback_summary
        )

    async def _learn_from_watched_videos(self, ts: int, summary: dict[str, Any]) -> None:
        await self._learning_scheduler.learn_from_watched_videos(ts, summary)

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

    def _compute_interest_hit_score(self, text: str) -> float:
        return self._trigger_policy.compute_interest_hit_score(text)

    def _build_physical_signal(self, **kwargs: Any) -> PhysicalSignal:
        return self._trigger_policy.build_physical_signal(**kwargs)

    async def _wait_reply_delay(self, started_at: float, *, is_followup: bool = False) -> None:
        await self._trigger_policy.wait_reply_delay(started_at, is_followup=is_followup)

    def _is_reply_to_bot(
        self,
        session_id: SessionId,
        reply_message_id: ExternalMessageIdInput,
        self_id: UserId,
    ) -> bool:
        return self._trigger_policy.is_reply_to_bot(session_id, reply_message_id, self_id)

    def _effective_debounce_delay(self, is_followup: bool) -> float:
        return self._trigger_policy.effective_debounce_delay(is_followup)

    def _enrich_at_mentions(
        self,
        session_id: SessionId,
        content: str,
        at_user_ids: list[UserId],
    ) -> str:
        return self._trigger_policy.enrich_at_mentions(session_id, content, at_user_ids)

    def _decide_group_trigger(self, **kwargs: Any) -> _TriggerDecision:
        return self._trigger_policy.decide_group_trigger(**kwargs)

    def _build_speaker_cards(self, session_id: SessionId, items: list[_PendingMessageItem]) -> str:
        return self._reply_pipeline.build_speaker_cards(session_id, items)

    @staticmethod
    def _make_pending_item(
        adapter: PlatformAdapter,
        msg: IncomingMessage,
        display_content: str,
        row_id: int,
        is_direct: bool,
        is_followup: bool = False,
    ) -> _PendingMessageItem:
        return ReplyPipeline.make_pending_item(
            adapter, msg, display_content, row_id, is_direct, is_followup=is_followup
        )

    @staticmethod
    def _summarize_burst_senders(items: list[_PendingMessageItem]) -> _BurstSummary:
        return ReplyPipeline.summarize_burst_senders(items)

    async def _collect_quoted_and_images(
        self,
        adapter: PlatformAdapter,
        session_id: SessionId,
        items: list[_PendingMessageItem],
    ) -> tuple[str, list[PreparedImage], set[ExternalMessageId]]:
        return await self._reply_pipeline.collect_quoted_and_images(adapter, session_id, items)

    def _select_context_history(self, **kwargs: Any) -> tuple[list[StoredMessage], str]:
        return self._reply_pipeline.select_context_history(**kwargs)

    async def _deliver_reply_and_record(self, **kwargs: Any) -> None:
        await self._reply_pipeline.deliver_reply_and_record(**kwargs)

    async def _flush_burst(
        self,
        session_id: SessionId,
        items: list[_PendingMessageItem],
    ) -> None:
        await self._reply_pipeline.flush_burst(session_id, items)

    # === 统一入站分发入口 ===
    async def handle_incoming(self, msg: IncomingMessage, adapter: PlatformAdapter) -> None:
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

    def _activate_direct_window_and_backfill(
        self,
        session_id: SessionId,
        *,
        now_ts: float,
    ) -> int:
        return self._trigger_policy.activate_direct_window_and_backfill(session_id, now_ts=now_ts)

    async def _handle_group_incoming(self, msg: IncomingMessage, adapter: PlatformAdapter) -> None:
        await self._trigger_policy.handle_group_incoming(msg, adapter)

    async def _handle_private_incoming(self, msg: IncomingMessage, adapter: PlatformAdapter) -> None:
        if msg.user_id not in self.cfg.allowed_private_users:
            if msg.user_id not in self._seen_unallowed_users:
                self._seen_unallowed_users.add(msg.user_id)
                hint_id = msg.target_id if msg.platform == "qq" else msg.user_id
                logger.info(
                    "收到未在私聊白名单中的消息 user_id=%s (%s)，已默认拒绝；如需允许私聊请将 %s 加入 .env 的 ALLOWED_PRIVATE_USERS",
                    msg.user_id,
                    msg.nickname,
                    hint_id,
                )
            return

        session_id = msg.session_id
        self.memory.upsert_user_profile(
            session_id=session_id,
            user_id=msg.user_id,
            nickname=msg.nickname,
            memo=None,
        )

        async def _cmd_send_text(**kwargs: Any) -> ExternalMessageId | None:
            return await self._send_via_adapter_text(adapter, **kwargs)

        async def _cmd_resolve_quoted(rid: ExternalMessageIdInput) -> str:
            text, _ = await self._resolve_quoted_message(adapter, session_id, rid, msg.self_id)
            return text

        if await self.commands.handle(
            CommandContext(
                session_id=session_id,
                target_id=msg.target_id,
                user_id=msg.user_id,
                self_id=msg.self_id,
                message_id=msg.message_id,
                nickname=msg.nickname,
                text=msg.text,
                at_user_ids=[],
                is_private=True,
                is_public_channel=bool(adapter.capabilities.is_public_channel),
                reply_message_id=msg.reply_message_id,
                send_text=_cmd_send_text,
                resolve_quoted_text=_cmd_resolve_quoted,
            )
        ):
            return

        row_id = self.memory.save_message(
            session_id=session_id,
            message_id=msg.message_id,
            user_id=msg.user_id,
            nickname=msg.nickname,
            role="user",
            content=msg.display_content or "[图片/表情包]",
            image_urls=msg.image_urls,
            created_at=msg.created_at,
        )
        if self.cfg.auto_caption_images and msg.image_urls:
            self._spawn_task(
                self._caption_message_background(row_id, msg.image_urls, session_id=msg.session_id)
            )
        self.growth.maybe_schedule(session_id)
        self.owner_memory.maybe_schedule_from_private(session_id, msg.user_id, msg.text)
        self.state_engine.observe_signal(
            self._build_physical_signal(
                session_id=session_id,
                user_id=msg.user_id,
                text=msg.text,
                now_ts=msg.created_at,
                adapter=adapter,
                has_images=bool(msg.image_urls),
                is_direct_call=True,
            )
        )
        if is_owner_dm(session_id, self.cfg.owner_users):
            self.lifecycle_scheduler.on_user_reply(msg.created_at)

        if session_id in self._muted_sessions:
            return

        private_action_ctx = self._build_action_context(
            adapter,
            platform=msg.platform,
            session_id=session_id,
            target_id=msg.target_id,
            user_id=msg.user_id,
            self_id=msg.self_id,
            text=msg.text,
            is_private=True,
            has_images=bool(msg.image_urls),
            has_pending_burst=self.debouncer.has_pending(session_id),
            is_direct_signal=True,
        )
        if self.actions.dispatch(private_action_ctx):
            return

        is_followup = self.interjection.is_in_active_window(
            session_id, self.cfg.active_chat_window_seconds
        )
        priv_delay = max(
            self._effective_debounce_delay(is_followup),
            self.cooldown.remaining_seconds(session_id, is_direct=True),
        )
        self.debouncer.push(
            session_id,
            self._make_pending_item(
                adapter,
                msg,
                msg.display_content,
                row_id,
                is_direct=True,
                is_followup=is_followup,
            ),
            delay_override=priv_delay,
        )

    async def shutdown(self) -> None:
        """优雅释放大脑所有后台任务、HTTP 连接、技能句柄与 SQLite 数据库。"""
        await self.debouncer.cancel_all()
        await self.llm.error_reporter.flush_pending_notifications()
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        await self.http_client.aclose()
        await self.skills.shutdown_all()
        self.memory.close()
        logger.info("%s 大脑已安全关闭，memory.db 已保存。", self.cfg.bot_name)
