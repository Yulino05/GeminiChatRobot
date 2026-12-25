"""机器人核心大脑（全平台共用，基于命名空间会话/用户 ID 与可插拔技能架构）。

统一接收来自任意外设适配器的标准化消息，完成指令路由、记忆持久化、上下文注意力筛选、
主人全局记忆注入、可插拔领域技能检索、多模态对话与多气泡拟人回复，不依赖任何特定平台协议或特定游戏硬编码。
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import logging
from pathlib import Path
import random
import time
from typing import Any, Callable, Sequence

import httpx

from actions import (
    ActionContext,
    ActionRegistry,
    FeedBotAction,
    KeywordStickerAction,
    RepeatPlusOneAction,
)
from core.changelog_tool import ChangelogManager
from core.commands import CommandContext, CommandHandler
from core.config import Settings
from core.content_assets import (
    CatchphraseManager,
    FoodLexiconManager,
    MemeManager,
    StickerManager,
    extract_sticker_tag,
)
from core.context_attention import AttentionKeywordManager, ContextAttentionEngine
from core.identifiers import (
    SessionId,
    UserId,
    extract_platform,
    extract_raw_id,
    is_owner_dm,
    make_dm_session_id_for_user,
    normalize_session_id,
    normalize_user_id,
)
from core.knowledge import KnowledgeBase, KnowledgeMaintainer
from core.listening_window import BufferedTextItem, GroupListeningWindowManager
from core.llm import ChatReplyResult, GeminiLLM
from core.llm_error_reporter import LLMErrorEvent
from core.media import PreparedImage, download_and_prepare_images
from core.memory import MemoryStore, StoredMessage
from core.owner_memory import OwnerMemoryService
from core.pacing import (
    BotPeerBreaker,
    DynamicInterjectionTracker,
    GroupCooldown,
    MessageDebouncer,
    compute_bubble_typing_delay,
    is_pass_reply,
    should_trigger_reply,
    split_human_bubbles,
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
    is_in_sleep_hours,
)
from core.profile_growth import ProfileGrowthService
from core.protocol import IncomingMessage, PlatformAdapter
from skills import SkillPromptInjection, SkillRegistry, StarCitizenGuideSkill, VideoWatcherSkill

logger = logging.getLogger("jiqimao.brain")

# === 运行时缓存、检索与拟人交互常数 ===
_MAX_BURST_ITEMS: int = 5
_HTTP_TIMEOUT_SECONDS: float = 15.0
_BOT_SENT_MSG_CACHE_SIZE: int = 500
_SEEN_EVENT_MSG_CACHE_SIZE: int = 1000
_MIN_ATTENTION_FETCH_LIMIT: int = 40
_RECENT_HISTORY_FOR_BOT_TEXTS: int = 8
_RECENT_BOT_TEXTS_LIMIT: int = 2
_MEME_SCAN_RECENT_MESSAGES: int = 3
_AUTO_CAPTION_MAX_IMAGES: int = 2
_CHANGELOG_PROMPT_LIMIT: int = 4
_GROUP_RELATIONS_LIMIT: int = 10
_STICKER_SEND_DELAY_RANGE: tuple[float, float] = (0.4, 0.9)
_LOG_REPLY_PREVIEW_CHARS: int = 80
_LEARNING_INITIAL_DELAY_SECONDS: float = 60.0
_LEARNING_DAILY_INTERVAL_SECONDS: int = 86400
_PROACTIVE_TICK_INTERVAL_SECONDS: float = 1200.0
_LEARNING_SNIPPET_MAX_MESSAGES: int = 25
_LEARNING_MEDIA_PLACEHOLDERS: frozenset[str] = frozenset(
    {"", "[图片/表情包]", "[大表情]", "[QQ小黄脸]", "（发了一张表情包）", "[非文本消息]"}
)
_SELF_REFLECTION_QUERY_CUES: tuple[str, ...] = (
    "日记",
    "学了什么",
    "学了啥",
    "学到什么",
    "学到啥",
    "最近关注",
    "关注什么",
    "关注啥",
    "感兴趣",
    "兴趣",
    "记住什么",
    "记住了什么",
    "记了什么",
    "记了啥",
    "笔记",
    "反思",
    "自省",
    "小本本",
)
_QUESTION_MODE_CUES: tuple[str, ...] = (
    "?",
    "？",
    "什么",
    "啥",
    "怎么",
    "怎样",
    "如何",
    "为什么",
    "为啥",
    "为何",
    "看看",
    "说说",
    "讲讲",
    "帮我",
    "能不能",
    "可不可以",
    "多少",
    "哪里",
    "哪儿",
    "哪个",
    "是谁",
    "有没有",
    "是不是",
    "懂不懂",
    "知道吗",
    "记得吗",
)


@dataclass
class _PendingMessageItem:
    """连发合并缓冲队列中的单条待回复消息快照。"""

    adapter: PlatformAdapter
    platform: str
    session_id: SessionId
    target_id: str
    is_private: bool
    user_id: UserId
    self_id: UserId
    message_id: int | None
    nickname: str
    display_content: str
    image_urls: list[str]
    reply_message_id: int | None
    row_id: int
    is_direct: bool
    received_at: float
    is_followup: bool = False
    at_user_ids: list[UserId] = field(default_factory=list)


@dataclass
class _BurstSummary:
    """一次连发合并批次的说话人聚合结果。"""

    unique_senders: list[tuple[UserId, str]]
    current_sender: str
    current_content: str
    reply_target_msg_id: int | None


@dataclass
class _TriggerDecision:
    """群消息触发评估结果。"""

    should_queue: bool
    is_direct: bool
    debounce_delay: float
    interject_mode: str = ""
    attn_score: float | None = None
    eff_prob: float = 0.0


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
        self.fixed_system_prefix: str = self.dialogue_renderer.render_fixed_prefix(
            self.sealed_snapshot.preset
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

        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._adapters: dict[str, PlatformAdapter] = {}
        self._seen_unallowed_groups: set[SessionId] = set()
        self._seen_unallowed_users: set[UserId] = set()
        self._muted_sessions: set[SessionId] = set()
        self._session_locks: dict[SessionId, asyncio.Lock] = {}
        self._bot_sent_msg_ids: deque[int] = deque(maxlen=_BOT_SENT_MSG_CACHE_SIZE)
        self._seen_event_msg_queue: deque[tuple[SessionId, int]] = deque(
            maxlen=_SEEN_EVENT_MSG_CACHE_SIZE
        )
        self._seen_event_msg_set: set[tuple[SessionId, int]] = set()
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
        self._learning_tick_lock: asyncio.Lock | None = None
        self._learning_loop_task: asyncio.Task[Any] | None = None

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
        clean = (text or "").strip()
        return bool(clean) and any(cue in clean for cue in _SELF_REFLECTION_QUERY_CUES)

    @staticmethod
    def _is_question_mode(text: str) -> bool:
        clean = (text or "").strip()
        return bool(clean) and any(cue in clean for cue in _QUESTION_MODE_CUES)

    def _build_self_knowledge_context(self, *, include_diary: bool = False) -> str:
        """0 Token 拉取真实日记（仅主人私聊）、活跃兴趣与自我知识笔记，供自省/学习提问如实作答。"""
        interests = self.memory.interests.list_interests(limit=6, min_score=40.0)
        interest_lines = (
            [
                f"- {it.topic}（兴趣分 {it.score:.0f}"
                f"{'，看法：' + it.stance_note if it.stance_note else ''}）"
                for it in interests
            ]
            if interests
            else ["- （暂无：最近还没培养出明显的新兴趣）"]
        )

        notes = sorted(
            self.knowledge_maintainer.load_all_notes(include_deprecated=False),
            key=lambda n: n.updated_at or "",
            reverse=True,
        )[:4]
        note_lines = (
            [f"- [{n.category}] {n.title}：{n.content[:80]}" for n in notes]
            if notes
            else ["- （暂无：小本本里还没记下新笔记）"]
        )

        sections: list[str] = []
        if include_diary:
            recent_events = self.memory.timeline.get_recent_events(limit=12)
            diaries = [ev for ev in recent_events if ev.event_type == "daily_diary"][:3]
            diary_lines = (
                [f"- {ev.first_person_summary}" for ev in diaries]
                if diaries
                else ["- （暂无：最近还没写过日记）"]
            )
            sections.append("近期日记：\n" + "\n".join(diary_lines))

        sections.append("近期关注的兴趣：\n" + "\n".join(interest_lines))
        sections.append("近期学到的笔记：\n" + "\n".join(note_lines))

        header = (
            "【你的真实日记、近期兴趣与学习笔记（严格按以下事实如实回答；某项为“暂无”时老实说还没写/还没学到，禁止编造内容，也不要用“才不告诉你”搪塞）】"
            if include_diary
            else "【你的近期兴趣与学习笔记（严格按以下事实如实回答；某项为“暂无”时老实说还没学到，禁止编造内容；私人日记仅在和主人私聊时分享，群里无需展开日记原文）】"
        )
        return header + "\n" + "\n".join(sections)

    def _compute_interest_hit_score(self, text: str) -> float:
        lowered = (text or "").lower()
        if not lowered:
            return 0.0
        best = 0.0
        for item in self.memory.interests.list_interests(limit=50, min_score=60.0):
            if item.topic and item.topic.lower() in lowered:
                best = max(best, item.score)
        return best

    def _build_physical_signal(
        self,
        *,
        session_id: SessionId,
        user_id: UserId,
        text: str,
        now_ts: int,
        adapter: PlatformAdapter,
        burst_count: int = 1,
        has_images: bool = False,
        is_reply_or_followup: bool = False,
        is_direct_call: bool = False,
        is_command: bool = False,
    ) -> PhysicalSignal:
        return PhysicalSignal(
            session_id=session_id,
            user_id=user_id,
            text=text,
            now_ts=now_ts,
            burst_count=burst_count,
            image_or_sticker_ratio=(1.0 if has_images and not (text or "").strip() else (0.5 if has_images else 0.0)),
            is_reply_or_followup=is_reply_or_followup,
            interest_hit_score=self._compute_interest_hit_score(text),
            is_owner_dm=is_owner_dm(session_id, self.cfg.owner_users),
            is_public_channel=bool(adapter.capabilities.is_public_channel),
            is_direct_call=is_direct_call,
            is_command=is_command,
        )

    async def run_proactive_tick(
        self,
        *,
        now_ts: int | None = None,
        local_hour: int | None = None,
        min_interval_seconds: int = 3600,
    ) -> list[ProactiveDecision]:
        """Phase 4 主动分享调度入口：统一通过 `self._adapters` 派发并校验全部 7 项硬门禁。"""
        results: list[ProactiveDecision] = []
        for owner_uid in sorted(self.cfg.owner_users):
            plat = extract_platform(owner_uid, default="qq")
            adapter = self._adapters.get(plat) or self._adapters.get("qq")
            if adapter is None:
                continue
            dm_session_id = make_dm_session_id_for_user(owner_uid, default_platform=plat)
            recent = self.memory.get_recent_messages(dm_session_id, limit=1)
            last_chat_ts = recent[-1].created_at if recent else 0
            decision = await self.lifecycle_scheduler.evaluate_and_maybe_send(
                adapter=adapter,
                target_session_id=dm_session_id,
                last_chat_ts=last_chat_ts,
                now_ts=now_ts,
                local_hour=local_hour,
                min_interval_seconds=min_interval_seconds,
                is_muted=(dm_session_id in self._muted_sessions),
            )
            results.append(decision)
        return results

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
    async def _noop_send_text(**kwargs: Any) -> int | None:
        return None

    def _inc_reply_count(self) -> None:
        self._reply_count += 1

    def _is_duplicate_event_message(self, session_id: SessionId, message_id: int | None) -> bool:
        """按 `(session_id, message_id)` 去重，防止协议端重复推送导致重复回复。"""
        if message_id is None:
            return False
        key = (session_id, message_id)
        if key in self._seen_event_msg_set:
            logger.debug("跳过重复推送的消息 event (session=%s, msg_id=%d)", session_id, message_id)
            return True
        if len(self._seen_event_msg_queue) == self._seen_event_msg_queue.maxlen:
            oldest = self._seen_event_msg_queue.popleft()
            self._seen_event_msg_set.discard(oldest)
        self._seen_event_msg_queue.append(key)
        self._seen_event_msg_set.add(key)
        return False

    def _get_session_lock(self, session_id: SessionId) -> asyncio.Lock:
        sid = normalize_session_id(session_id)
        lock = self._session_locks.get(sid)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[sid] = lock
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

    def _remember_bot_sent_id(self, msg_id: int | None) -> int | None:
        if msg_id is not None:
            self._bot_sent_msg_ids.append(int(msg_id))
        return msg_id

    async def _send_via_adapter_text(
        self,
        adapter: PlatformAdapter,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: int | None = None,
    ) -> int | None:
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
    ) -> int | None:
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
        reply_message_id: int | None,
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

    async def _wait_reply_delay(
        self,
        started_at: float,
        *,
        is_followup: bool = False,
    ) -> None:
        cfg_low, cfg_high = self.cfg.reply_delay_range
        if cfg_high <= 0:
            return
        if is_followup:
            fu_low, fu_high = self.cfg.followup_delay_range
            low = min(cfg_low, fu_low)
            high = min(cfg_high, fu_high)
        else:
            low, high = cfg_low, cfg_high
        if high <= 0:
            return
        target = random.uniform(low, high) if high > low else low
        remaining = target - (time.monotonic() - started_at)
        if remaining > 0:
            await asyncio.sleep(remaining)

    def _is_reply_to_bot(
        self,
        session_id: SessionId,
        reply_message_id: int | None,
        self_id: UserId,
    ) -> bool:
        if reply_message_id is None:
            return False
        if reply_message_id in self._bot_sent_msg_ids:
            return True
        stored = self.memory.get_message_by_platform_id(session_id, reply_message_id)
        return stored is not None and (stored.role == "assistant" or stored.user_id == self_id)

    def _effective_debounce_delay(self, is_followup: bool) -> float:
        normal = self.cfg.message_debounce_seconds
        if not is_followup:
            return normal
        return min(normal, self.cfg.followup_debounce_seconds)

    def _is_owner(self, user_id: UserId) -> bool:
        return normalize_user_id(user_id) in self.cfg.owner_users

    def _is_admin(self, user_id: UserId) -> bool:
        uid = normalize_user_id(user_id)
        return uid in self.cfg.admin_users or uid in self.cfg.owner_users

    def _enrich_at_mentions(
        self,
        session_id: SessionId,
        content: str,
        at_user_ids: list[UserId],
    ) -> str:
        if not content or not at_user_ids:
            return content
        known = self.memory.get_known_nicknames(session_id, at_user_ids)
        enriched = content
        for uid, nick in known.items():
            raw_uid = extract_raw_id(uid)
            enriched = enriched.replace(f"@{uid}", f"@{nick}(ID:{uid})")
            if raw_uid and f"@{raw_uid}" in enriched:
                enriched = enriched.replace(f"@{raw_uid}", f"@{nick}(ID:{uid})")
        return enriched

    def _build_speaker_cards(self, session_id: SessionId, items: list[_PendingMessageItem]) -> str:
        lines: list[str] = []
        seen_uids: set[UserId] = set()
        for it in items:
            if it.user_id in seen_uids:
                continue
            seen_uids.add(it.user_id)
            profile = self.memory.get_user_profile(session_id, it.user_id)
            traits = profile.traits if (profile and profile.traits) else "暂无"
            memo = profile.memo if (profile and profile.memo) else "暂无"
            if self._is_owner(it.user_id):
                role_label = "主人"
            elif self._is_admin(it.user_id):
                role_label = "管理员"
            elif it.user_id in self.cfg.bot_peer_users:
                role_label = "友军机器人"
            else:
                role_label = "好友" if it.is_private else "群友"
            lines.append(
                f"- 昵称：{it.nickname} | ID：{it.user_id} | 身份：{role_label}"
                f" | 性格：{traits} | 备注：{memo}"
            )
        return "\n".join(lines)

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
        msg_id: int | None,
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
        async def _send_text(**kwargs: Any) -> int | None:
            return await self._send_via_adapter_text(adapter, **kwargs)

        async def _send_image(**kwargs: Any) -> int | None:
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

    @staticmethod
    def _format_desensitized_group_snippet(
        messages: Sequence[StoredMessage],
        *,
        max_lines: int = _LEARNING_SNIPPET_MAX_MESSAGES,
    ) -> str:
        """将群聊消息整理为脱敏文本片段（去群号/去用户 ID/滤空图占位，供后台学习安全使用）。"""
        lines: list[str] = []
        for m in messages:
            text = (m.content or "").strip()
            if m.image_caption:
                text = f"{text}（图：{m.image_caption}）" if text else f"（图：{m.image_caption}）"
            if text in _LEARNING_MEDIA_PLACEHOLDERS:
                continue
            speaker = "我" if m.role == "assistant" else "群友"
            lines.append(f"{speaker}: {text[:160]}")
        return "\n".join(lines[-max(1, int(max_lines)) :])

    def _record_group_learning_activity(
        self,
        session_id: SessionId,
        display_content: str,
    ) -> None:
        """记录有效群聊消息增量（仅限群聊，绝不纳入私聊原话）。"""
        if (display_content or "").strip() in _LEARNING_MEDIA_PLACEHOLDERS:
            return
        self._interest_pending_msgs[session_id] = (
            self._interest_pending_msgs.get(session_id, 0) + 1
        )
        self._knowledge_pending_msgs[session_id] = (
            self._knowledge_pending_msgs.get(session_id, 0) + 1
        )

    async def run_learning_tick(self, now_ts: int | None = None) -> dict[str, Any]:
        """执行一轮 MUAI 四大长期学习模块调度（静默写库与日志，异常隔离不中断主循环）。"""
        ts = int(now_ts if now_ts is not None else time.time())
        summary: dict[str, Any] = {
            "interests_decayed": 0,
            "interests_updated": 0,
            "reflection_ran": False,
            "drift_checked": False,
            "knowledge_notes_written": 0,
            "snapshot_created": False,
        }
        if self._learning_tick_lock is None:
            self._learning_tick_lock = asyncio.Lock()
        async with self._learning_tick_lock:
            # 1. 可培养兴趣演化 + 7 天静默遗忘衰减
            if self.cfg.enable_interest_evolution:
                if (ts - self._last_interest_decay_ts) >= _LEARNING_DAILY_INTERVAL_SECONDS:
                    try:
                        decayed = self.interest_service.decay_stale_interests(ts)
                        self._last_interest_decay_ts = ts
                        summary["interests_decayed"] = decayed
                        if decayed > 0:
                            logger.info("长期学习[兴趣衰减] 已衰减 %d 条 7 天未提及兴趣", decayed)
                    except Exception as exc:
                        logger.warning("长期学习[兴趣衰减] 异常: %s", exc)

                threshold = self.cfg.interest_evolution_interval_messages
                ready_sids = [
                    sid for sid, cnt in list(self._interest_pending_msgs.items()) if cnt >= threshold
                ]
                for sid in ready_sids:
                    recent = self.memory.get_recent_messages(sid, limit=_LEARNING_SNIPPET_MAX_MESSAGES)
                    snippet = self._format_desensitized_group_snippet(recent)
                    if not snippet:
                        self._interest_pending_msgs[sid] = 0
                        continue
                    prev_err_ts = self.interest_service._last_error_ts
                    if (
                        prev_err_ts > 0
                        and (ts - prev_err_ts) < self.interest_service._error_cooldown_seconds
                    ):
                        continue
                    try:
                        updated = await self.interest_service.evaluate_and_update(
                            snippet,
                            now_ts=ts,
                            weight=self.cfg.qq_interest_weight,
                        )
                        if self.interest_service._last_error_ts == prev_err_ts:
                            self._interest_pending_msgs[sid] = 0
                        summary["interests_updated"] += len(updated)
                        if updated:
                            logger.info(
                                "长期学习[兴趣演化] 会话 %s 更新 %d 条兴趣: %s",
                                sid,
                                len(updated),
                                "、".join(f"{it.topic}({it.score:.0f})" for it in updated),
                            )
                    except Exception as exc:
                        logger.warning("长期学习[兴趣演化] 会话 %s 异常: %s", sid, exc)

            # 2. 夜间反思与慢语义校准（零事件当日 0 Token 跳过；严禁读取私聊原话）
            if self.cfg.enable_daily_reflection:
                try:
                    since_ts = ts - _LEARNING_DAILY_INTERVAL_SECONDS
                    today_summaries = self.memory.get_recent_group_summaries_since(
                        since_ts=since_ts,
                        limit=6,
                    )
                    if not today_summaries:
                        day_group_msgs = self.memory.get_recent_group_messages_since(
                            since_ts=since_ts,
                            limit=30,
                        )
                        fallback_snippet = self._format_desensitized_group_snippet(
                            day_group_msgs,
                            max_lines=12,
                        )
                        if fallback_snippet:
                            today_summaries = [fallback_snippet]
                    refl = await self.reflection_service.run_daily_reflection(
                        now_ts=ts,
                        today_summaries=today_summaries,
                        trigger_hour=self.cfg.reflection_trigger_hour,
                    )
                    if refl is not None:
                        summary["reflection_ran"] = True
                        logger.info(
                            "长期学习[夜间反思] 已生成日记 (event_id=%d, mood_shift=%+d)",
                            refl.timeline_event_id,
                            refl.tomorrow_mood_shift,
                        )
                except Exception as exc:
                    logger.warning("长期学习[夜间反思] 异常: %s", exc)

            # 3. 独立周度风格漂移检查（每 7 天对照 id_snapshot.md，严禁修改快照）
            if self.cfg.enable_weekly_drift_check:
                try:
                    drift = await self.reflection_service.run_weekly_drift_check(now_ts=ts)
                    if drift is not None:
                        summary["drift_checked"] = True
                        logger.info(
                            "长期学习[周度漂移检查] 完成 (has_drift=%s, tag=%s)",
                            drift.has_drift,
                            drift.drift_tag,
                        )
                except Exception as exc:
                    logger.warning("长期学习[周度漂移检查] 异常: %s", exc)

            # 4. 实例自我知识库自动归档（prepare->validate->commit）与定期 zip 快照
            if self.cfg.enable_self_knowledge_maintenance:
                kb_threshold = self.cfg.self_knowledge_interval_messages
                ready_kb_sids = [
                    sid
                    for sid, cnt in list(self._knowledge_pending_msgs.items())
                    if cnt >= kb_threshold
                ]
                kb_caller = self._make_bg_structured_caller("自我知识库维护")
                for sid in ready_kb_sids:
                    recent = self.memory.get_recent_messages(sid, limit=_LEARNING_SNIPPET_MAX_MESSAGES)
                    snippet = self._format_desensitized_group_snippet(recent)
                    if not snippet:
                        self._knowledge_pending_msgs[sid] = 0
                        continue
                    err_before = self.llm.error_reporter.total_errors
                    try:
                        decision, note = await self.knowledge_maintainer.process_candidate(
                            raw_content=snippet,
                            source_trust="medium",
                            source_ref=f"group_batch:{ts}",
                            llm_caller=kb_caller,
                            now_ts=ts,
                        )
                        if (
                            self.llm.error_reporter.total_errors == err_before
                            and decision.rejected_reason != "empty_or_malformed_proposal"
                        ):
                            self._knowledge_pending_msgs[sid] = 0
                        if note is not None:
                            summary["knowledge_notes_written"] += 1
                            logger.info(
                                "长期学习[自我知识库] %s 笔记 %s (%s)",
                                decision.action,
                                note.id,
                                note.title,
                            )
                    except Exception as exc:
                        logger.warning("长期学习[自我知识库] 会话 %s 异常: %s", sid, exc)

            # 4.5 纳入近期未学习过的 B 站视频（watched_video）客观摘要，以标准权重 1.0 参与兴趣与知识演化
            await self._learn_from_watched_videos(ts, summary)

            if self.cfg.enable_self_knowledge_maintenance:
                if (summary["reflection_ran"] or summary["knowledge_notes_written"] > 0) and (
                    (ts - self._last_snapshot_ts) >= _LEARNING_DAILY_INTERVAL_SECONDS
                ):
                    try:
                        snap = self.knowledge_maintainer.create_snapshot(now_ts=ts)
                        self._last_snapshot_ts = ts
                        summary["snapshot_created"] = True
                        logger.info(
                            "长期学习[实例快照] 已创建备份 %s (%d bytes)",
                            snap.snapshot_id,
                            snap.size_bytes,
                        )
                    except Exception as exc:
                        logger.warning("长期学习[实例快照] 备份失败: %s", exc)

        return summary

    def _build_watched_video_learning_material(self, bvid_ref: str, fallback_summary: str) -> str:
        """优先读取 media_cache 中的视频客观资料，缺失时退回时间线摘要。"""
        clean_ref = (bvid_ref or "").strip()
        if clean_ref:
            cache_key = clean_ref if clean_ref.startswith("video:") else f"video:bili:{clean_ref}"
            data = self.memory.assets.get_media_cache(cache_key)
            if isinstance(data, dict):
                title = str(data.get("title") or "").strip()
                author = str(data.get("author") or "").strip()
                obj_summary = str(data.get("summary") or "").strip()
                hooks = data.get("hooks") if isinstance(data.get("hooks"), list) else []
                parts = [
                    f"观看视频：《{title}》（UP主：{author}）" if title else "",
                    f"客观摘要：{obj_summary}" if obj_summary else "",
                    f"看点：{'；'.join(str(h) for h in hooks[:4])}" if hooks else "",
                ]
                text = "\n".join(p for p in parts if p).strip()
                if text:
                    return text
        return (fallback_summary or "").strip()

    async def _learn_from_watched_videos(self, ts: int, summary: dict[str, Any]) -> None:
        """抽取近期未学习过的 watched_video 客观摘要（按 source_ref_id 去重），送入兴趣与知识维护。"""
        if not self.cfg.enable_interest_evolution and not self.cfg.enable_self_knowledge_maintenance:
            return
        since_ts = ts - 7 * _LEARNING_DAILY_INTERVAL_SECONDS
        video_events = self.memory.timeline.get_recent_events(
            limit=20,
            event_types=("watched_video",),
            since_ts=since_ts,
        )
        if not video_events:
            return

        kb_caller = (
            self._make_bg_structured_caller("视频知识归档")
            if self.cfg.enable_self_knowledge_maintenance
            else None
        )
        for ev in reversed(video_events):
            ref_key = (ev.source_ref_id or "").strip() or f"tl:{ev.id}"
            if ref_key in self._learned_video_refs:
                continue
            cache_marker_key = f"learned_video:{ref_key}"
            if self.memory.assets.get_media_cache(cache_marker_key) is not None:
                self._learned_video_refs.add(ref_key)
                continue

            material = self._build_watched_video_learning_material(
                ev.source_ref_id,
                ev.first_person_summary,
            )
            if not material:
                self._learned_video_refs.add(ref_key)
                self.memory.assets.save_media_cache(cache_marker_key, {"learned_at": ts})
                continue

            had_error = False
            if self.cfg.enable_interest_evolution:
                prev_err_ts = self.interest_service._last_error_ts
                if (
                    prev_err_ts > 0
                    and (ts - prev_err_ts) < self.interest_service._error_cooldown_seconds
                ):
                    had_error = True
                else:
                    try:
                        updated = await self.interest_service.evaluate_and_update(
                            material,
                            now_ts=ts,
                            weight=1.0,
                        )
                        if self.interest_service._last_error_ts != prev_err_ts:
                            had_error = True
                        summary["interests_updated"] += len(updated)
                        if updated:
                            logger.info(
                                "长期学习[视频兴趣] %s 更新 %d 条兴趣: %s",
                                ref_key,
                                len(updated),
                                "、".join(f"{it.topic}({it.score:.0f})" for it in updated),
                            )
                    except Exception as exc:
                        had_error = True
                        logger.warning("长期学习[视频兴趣] %s 异常: %s", ref_key, exc)

            if self.cfg.enable_self_knowledge_maintenance and kb_caller is not None:
                err_before = self.llm.error_reporter.total_errors
                try:
                    decision, note = await self.knowledge_maintainer.process_candidate(
                        raw_content=material,
                        source_trust="medium",
                        source_ref=f"watched_video:{ref_key}",
                        llm_caller=kb_caller,
                        now_ts=ts,
                    )
                    if (
                        self.llm.error_reporter.total_errors != err_before
                        or decision.rejected_reason == "empty_or_malformed_proposal"
                    ):
                        had_error = True
                    if note is not None:
                        summary["knowledge_notes_written"] += 1
                        logger.info(
                            "长期学习[视频知识] %s %s 笔记 %s (%s)",
                            ref_key,
                            decision.action,
                            note.id,
                            note.title,
                        )
                except Exception as exc:
                    had_error = True
                    logger.warning("长期学习[视频知识] %s 异常: %s", ref_key, exc)

            if not had_error:
                self._learned_video_refs.add(ref_key)
                self.memory.assets.save_media_cache(cache_marker_key, {"learned_at": ts})

    async def run_bili_auto_browse_tick(
        self,
        *,
        now_ts: int | None = None,
        local_hour: int | None = None,
        force: bool = False,
    ) -> Any:
        """Phase 4 低频自主只读刷 B 站：按高分兴趣搜索 → 去重已看 → 客观汇总入库（绝不主动发评）。"""
        ts = int(now_ts if now_ts is not None else time.time())
        if not force:
            if not self.cfg.enable_bili_auto_browse:
                return None
            hour = (
                int(local_hour) % 24
                if local_hour is not None
                else time.localtime(ts).tm_hour
            )
            if is_in_sleep_hours(hour, self.state_engine.knobs.sleep_hours):
                return None
            # 先按当前时间结算自然精力恢复与模式切换，避免清晨刚出休眠时段被昨夜快照误判跳过
            st = self.state_engine.advance_time(
                ts,
                local_hour=hour,
                update_last_active=False,
            )
            if st.energy <= 35.0 or st.activity_mode == "休眠":
                return None
            bili_adapter = self._adapters.get("bilibili")
            cb = getattr(bili_adapter, "circuit_breaker", None)
            if cb is not None and cb.is_open():
                return None
            base_sec = max(1800.0, float(self.cfg.bili_auto_browse_interval_hours) * 3600.0)
            needed = self._next_bili_browse_interval_sec or base_sec
            if self._last_bili_browse_ts > 0 and (ts - self._last_bili_browse_ts) < needed:
                return None

        interests = self.memory.interests.list_interests(limit=5, min_score=60.0)
        if not interests:
            return None

        chosen_interest = random.choice(interests[:3])
        report = await self._video_watcher_skill.browse_by_topic(chosen_interest.topic, limit=5)
        self._last_bili_browse_ts = ts
        base_sec = max(1800.0, float(self.cfg.bili_auto_browse_interval_hours) * 3600.0)
        self._next_bili_browse_interval_sec = base_sec * random.uniform(0.85, 1.15)
        if report is not None:
            logger.info(
                "自主探索[B站只读] 按兴趣「%s」浏览了《%s》(%s)，已入库待择机分享给主公",
                chosen_interest.topic,
                report.title,
                report.bvid,
            )
        return report

    async def _learning_loop(self) -> None:
        """后台常驻长期学习、自主探索与主动分享调度循环（支持 .env 热开关与优雅取消退出）。"""
        try:
            await asyncio.sleep(_LEARNING_INITIAL_DELAY_SECONDS)
            while True:
                if self.cfg.reload_if_changed():
                    self._sync_reloaded_config()
                if self.cfg.enable_auto_learning_loop:
                    await self.run_learning_tick()
                if self.cfg.enable_bili_auto_browse:
                    try:
                        await self.run_bili_auto_browse_tick()
                    except Exception as exc:
                        logger.warning("后台自主刷 B 站异常（已静默降级）: %s", exc)
                now_mono = time.monotonic()
                if (now_mono - self._last_proactive_loop_ts) >= _PROACTIVE_TICK_INTERVAL_SECONDS:
                    self._last_proactive_loop_ts = now_mono
                    try:
                        await self.run_proactive_tick()
                    except Exception as exc:
                        logger.warning("后台主动分享调度异常（已静默降级）: %s", exc)
                await asyncio.sleep(max(60.0, float(self.cfg.learning_tick_seconds)))
        except asyncio.CancelledError:
            logger.debug("MUAI 长期学习后台循环已安全停止。")
            raise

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

    def _decide_group_trigger(
        self,
        *,
        msg: IncomingMessage,
        adapter: PlatformAdapter,
        meme_hits: list[Any],
        meme_auto_trigger: bool,
        is_direct_signal: bool,
        is_reply_to_bot: bool,
        debounce_delay: float,
    ) -> _TriggerDecision:
        attn_score: float | None = None
        eff_prob = 0.0

        signal = self._build_physical_signal(
            session_id=msg.session_id,
            user_id=msg.user_id,
            text=msg.text,
            now_ts=msg.created_at,
            adapter=adapter,
            has_images=bool(msg.image_urls),
            is_reply_or_followup=is_reply_to_bot,
            is_direct_call=is_direct_signal,
        )
        state_gate = self.state_engine.evaluate_response_gate(signal)
        if state_gate.reason == "low_battery_rest_period":
            return _TriggerDecision(
                should_queue=False,
                is_direct=False,
                debounce_delay=debounce_delay,
            )
        if not state_gate.should_respond and not is_direct_signal and not meme_auto_trigger:
            return _TriggerDecision(
                should_queue=False,
                is_direct=False,
                debounce_delay=debounce_delay,
            )

        if meme_auto_trigger:
            trigger = self.cooldown.can_reply(msg.session_id, is_direct=True)
            is_direct = True
            interject_mode = "热梗触发"
        else:
            base_prob = self.cfg.get_reply_probability(msg.session_id)
            eff_prob, cd_scale, interject_mode = self.interjection.compute_effective_probability(
                group_id=msg.session_id,
                base_probability=base_prob,
                is_owner=self._is_owner(msg.user_id),
                idle_multiplier=self.cfg.idle_reply_multiplier,
                owner_multiplier=self.cfg.owner_reply_multiplier,
                streak_multiplier=self.cfg.streak_reply_multiplier,
                active_window=self.cfg.active_chat_window_seconds,
                max_ambient_streak=self.cfg.max_consecutive_ambient_replies,
            )
            # 上游状态机调制：对概率与冷却缩放施加钳制（冷却倍率限定 [0.5, 3.0]）
            eff_prob = max(0.0, min(1.0, eff_prob * state_gate.threshold_multiplier))
            cd_scale = max(0.5, min(3.0, cd_scale * state_gate.cooldown_multiplier))

            if self.cfg.enable_attention_activation and base_prob > 0 and not is_direct_signal:
                in_win, streak = self.interjection.get_streak_state(
                    msg.session_id, self.cfg.active_chat_window_seconds
                )
                is_replied_user, secs_since_reply = self.interjection.get_reply_affinity(
                    msg.session_id, msg.user_id, self.cfg.active_chat_window_seconds
                )
                recent_bot_texts: list[str] = []
                if in_win:
                    recent_msgs = self.memory.get_recent_messages(
                        msg.session_id, limit=_RECENT_HISTORY_FOR_BOT_TEXTS
                    )
                    recent_bot_texts = [
                        m.content for m in recent_msgs if m.role == "assistant" and m.content
                    ][-_RECENT_BOT_TEXTS_LIMIT:]
                merged_kw_rules = self.interest_service.merge_with_attention_rules(
                    self.attention_keywords.load_rules()
                )
                act = self.attention.evaluate_activation(
                    text=msg.text,
                    has_images=bool(msg.image_urls),
                    base_probability=base_prob,
                    dynamic_probability=eff_prob,
                    dynamic_cooldown_scale=cd_scale,
                    dynamic_mode=interject_mode,
                    is_owner=self._is_owner(msg.user_id),
                    in_active_window=in_win,
                    ambient_streak=streak,
                    max_ambient_streak=self.cfg.max_consecutive_ambient_replies,
                    keyword_rules=merged_kw_rules,
                    recent_bot_texts=recent_bot_texts,
                    meme_hits_count=len(meme_hits),
                    wake_threshold=self.cfg.attention_wake_threshold,
                    is_replied_user=is_replied_user,
                    seconds_since_bot_reply=secs_since_reply,
                )
                eff_prob = act.effective_probability
                cd_scale = max(0.5, min(3.0, act.cooldown_scale * state_gate.cooldown_multiplier))
                interject_mode = act.mode_label
                attn_score = act.score

            trigger, is_direct = should_trigger_reply(
                parsed=msg,
                bot_aliases=self.cfg.bot_aliases,
                random_probability=eff_prob,
                cooldown=self.cooldown,
                cooldown_scale=cd_scale,
                is_reply_to_bot=is_reply_to_bot,
            )

        if not trigger:
            if is_direct:
                rem = self.cooldown.remaining_seconds(msg.session_id, is_direct=True)
                delayed = max(debounce_delay, rem)
                logger.debug(
                    "[%s] 直呼消息命中短暂冷却，顺延 %.2fs 入队不丢弃",
                    msg.session_id,
                    delayed,
                )
                return _TriggerDecision(
                    should_queue=True,
                    is_direct=True,
                    debounce_delay=delayed,
                    interject_mode=interject_mode,
                    attn_score=attn_score,
                    eff_prob=eff_prob,
                )
            return _TriggerDecision(
                should_queue=False,
                is_direct=False,
                debounce_delay=debounce_delay,
            )

        return _TriggerDecision(
            should_queue=True,
            is_direct=is_direct,
            debounce_delay=debounce_delay,
            interject_mode=interject_mode,
            attn_score=attn_score,
            eff_prob=eff_prob,
        )

    def _activate_direct_window_and_backfill(
        self,
        session_id: SessionId,
        *,
        now_ts: float,
    ) -> int:
        """开启/续期直呼 5 分钟常驻窗口，并将静默微缓存以纯文本形式补写进短期上下文（绝不触发识图/画像/学习计数）。"""
        buffered = self.listening_window.activate_direct(session_id, now_ts=now_ts)
        for item in buffered:
            self.memory.save_message(
                session_id=item.session_id,
                message_id=item.message_id,
                user_id=item.user_id,
                nickname=item.nickname,
                role="user",
                content=item.content,
                image_urls=None,
                created_at=item.created_at,
            )
        return len(buffered)

    async def _handle_group_incoming(self, msg: IncomingMessage, adapter: PlatformAdapter) -> None:
        allow_public_at = bool(adapter.capabilities.is_public_channel and msg.is_at_bot)
        if not allow_public_at and msg.session_id not in self.cfg.allowed_groups:
            if msg.session_id not in self._seen_unallowed_groups:
                self._seen_unallowed_groups.add(msg.session_id)
                hint_id = msg.target_id if msg.platform == "qq" else msg.session_id
                logger.info(
                    "收到未在白名单中的群消息 session=%s (发送者: %s)，已默认拒绝；如需启用请将 %s 加入 .env 的 ALLOWED_GROUPS",
                    msg.session_id,
                    msg.nickname,
                    hint_id,
                )
            return

        display_content = (
            self._enrich_at_mentions(msg.session_id, msg.display_content, msg.at_user_ids)
            if msg.at_user_ids
            else msg.display_content
        )
        is_public = bool(adapter.capabilities.is_public_channel)
        use_window_gate = (not is_public) and self.cfg.enable_windowed_listening
        window_now_ts = time.time()
        event_ts = float(msg.created_at if msg.created_at else window_now_ts)

        if not is_public:
            async def _cmd_send_text(**kwargs: Any) -> int | None:
                return await self._send_via_adapter_text(adapter, **kwargs)

            if await self.commands.handle(
                CommandContext(
                    session_id=msg.session_id,
                    target_id=msg.target_id,
                    user_id=msg.user_id,
                    self_id=msg.self_id,
                    message_id=msg.message_id,
                    nickname=msg.nickname,
                    text=msg.text,
                    at_user_ids=msg.at_user_ids,
                    is_private=False,
                    is_at_bot=msg.is_at_bot,
                    is_public_channel=False,
                    send_text=_cmd_send_text,
                )
            ):
                if use_window_gate:
                    self._activate_direct_window_and_backfill(msg.session_id, now_ts=window_now_ts)
                return

        session_memes = self.memory.get_session_memes(msg.session_id)
        meme_hits, meme_auto_trigger = self.memes.match_text(msg.text, session_memes=session_memes)
        called_by_name = any(alias and alias in msg.text for alias in self.cfg.bot_aliases)
        is_reply_to_bot = self._is_reply_to_bot(msg.session_id, msg.reply_message_id, msg.self_id)
        is_direct_signal = msg.is_at_bot or called_by_name or meme_auto_trigger or is_reply_to_bot

        if use_window_gate:
            if is_direct_signal:
                self._activate_direct_window_and_backfill(msg.session_id, now_ts=window_now_ts)
            else:
                st = self.state_engine.advance_time(int(event_ts), update_last_active=False)
                in_rest = self.state_engine.is_in_rest_period(int(event_ts))
                allowed, _listen_mode = self.listening_window.evaluate_ambient(
                    msg.session_id,
                    st.activity_mode,
                    window_now_ts,
                    energy=st.energy,
                    social_battery=st.social_battery,
                    in_rest=in_rest,
                )
                if not allowed:
                    self.listening_window.buffer_dormant_message(
                        msg.session_id,
                        BufferedTextItem(
                            session_id=msg.session_id,
                            user_id=msg.user_id,
                            nickname=msg.nickname,
                            content=(display_content or "[图片/表情包]"),
                            message_id=msg.message_id,
                            created_at=msg.created_at,
                        ),
                    )
                    return

        self.memory.upsert_user_profile(
            session_id=msg.session_id,
            user_id=msg.user_id,
            nickname=msg.nickname,
            memo=None,
        )
        row_id = self.memory.save_message(
            session_id=msg.session_id,
            message_id=msg.message_id,
            user_id=msg.user_id,
            nickname=msg.nickname,
            role="user",
            content=display_content or "[图片/表情包]",
            image_urls=msg.image_urls,
            created_at=msg.created_at,
        )
        if self.cfg.auto_caption_images and msg.image_urls:
            self._spawn_task(
                self._caption_message_background(row_id, msg.image_urls, session_id=msg.session_id)
            )
        self.growth.maybe_schedule(msg.session_id)
        self._record_group_learning_activity(msg.session_id, display_content)
        if msg.session_id in self._muted_sessions:
            return

        is_peer_bot = msg.user_id in self.cfg.bot_peer_users
        peer_min_delay = 0.0
        if is_peer_bot:
            peer_allowed, peer_min_delay, peer_reason = self.peer_breaker.evaluate_peer_message(
                msg.session_id,
                max_rounds=self.cfg.bot_peer_max_rounds,
                round_interval_range=self.cfg.bot_peer_round_interval_range,
                cooldown_seconds=self.cfg.bot_peer_cooldown_seconds,
            )
            if not peer_allowed:
                logger.info(
                    "[%s] 友军机器人(%s)互聊熔断拦截 (%s，剩余冷却=%.0fs)，仅记录上下文不回复",
                    msg.session_id,
                    msg.user_id,
                    peer_reason,
                    self.peer_breaker.remaining_cooldown(msg.session_id),
                )
                return
        else:
            self.peer_breaker.on_human_message(msg.session_id)

        # 仅被直呼时视为实际互动（扣精力并刷新 last_active_ts）；路过围观不扣精力、不打断白天静默恢复
        self.state_engine.observe_signal(
            self._build_physical_signal(
                session_id=msg.session_id,
                user_id=msg.user_id,
                text=msg.text,
                now_ts=msg.created_at,
                adapter=adapter,
                has_images=bool(msg.image_urls),
                is_direct_call=is_direct_signal,
            ),
            engaged=is_direct_signal,
        )
        is_followup = self.interjection.is_in_active_window(
            msg.session_id, self.cfg.active_chat_window_seconds
        )
        debounce_delay = max(
            self._effective_debounce_delay(is_followup or is_reply_to_bot),
            peer_min_delay,
        )
        has_pending = self.debouncer.has_pending(msg.session_id)

        if not is_peer_bot and not is_public:
            action_ctx = self._build_action_context(
                adapter,
                platform=msg.platform,
                session_id=msg.session_id,
                target_id=msg.target_id,
                user_id=msg.user_id,
                self_id=msg.self_id,
                text=msg.text,
                is_private=False,
                at_user_ids=msg.at_user_ids,
                is_at_bot=msg.is_at_bot,
                has_images=bool(msg.image_urls),
                has_pending_burst=has_pending,
                is_direct_signal=is_direct_signal,
            )
            if self.actions.dispatch(action_ctx):
                return

        if has_pending:
            pending_users = {it.user_id for it in self.debouncer.peek_items(msg.session_id)}
            if msg.user_id in pending_users or is_direct_signal:
                self.debouncer.push(
                    msg.session_id,
                    self._make_pending_item(
                        adapter,
                        msg,
                        display_content,
                        row_id,
                        is_direct_signal,
                        is_followup=is_followup or is_reply_to_bot,
                    ),
                    delay_override=debounce_delay,
                )
            return

        decision = self._decide_group_trigger(
            msg=msg,
            adapter=adapter,
            meme_hits=meme_hits,
            meme_auto_trigger=meme_auto_trigger,
            is_direct_signal=is_direct_signal,
            is_reply_to_bot=is_reply_to_bot,
            debounce_delay=debounce_delay,
        )
        if not decision.should_queue:
            return

        if not decision.is_direct:
            if decision.attn_score is not None:
                logger.info(
                    "[%s] 注意力唤醒命中 (%s, 分数=%.2f, 概率=%.0f%%)",
                    msg.session_id,
                    decision.interject_mode,
                    decision.attn_score,
                    decision.eff_prob * 100,
                )
            else:
                logger.debug(
                    "[%s] 动态插话命中 (%s, 有效概率=%.0f%%)",
                    msg.session_id,
                    decision.interject_mode,
                    decision.eff_prob * 100,
                )

        self.debouncer.push(
            msg.session_id,
            self._make_pending_item(
                adapter,
                msg,
                display_content,
                row_id,
                decision.is_direct,
                is_followup=is_followup or is_reply_to_bot,
            ),
            delay_override=decision.debounce_delay,
        )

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

        async def _cmd_send_text(**kwargs: Any) -> int | None:
            return await self._send_via_adapter_text(adapter, **kwargs)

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
                send_text=_cmd_send_text,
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

    @staticmethod
    def _make_pending_item(
        adapter: PlatformAdapter,
        msg: IncomingMessage,
        display_content: str,
        row_id: int,
        is_direct: bool,
        is_followup: bool = False,
    ) -> _PendingMessageItem:
        return _PendingMessageItem(
            adapter=adapter,
            platform=msg.platform,
            session_id=msg.session_id,
            target_id=msg.target_id,
            is_private=msg.is_private,
            user_id=msg.user_id,
            self_id=msg.self_id,
            message_id=msg.message_id,
            nickname=msg.nickname,
            display_content=display_content,
            image_urls=list(msg.image_urls),
            reply_message_id=msg.reply_message_id,
            row_id=row_id,
            is_direct=is_direct,
            received_at=time.monotonic(),
            is_followup=is_followup,
            at_user_ids=list(msg.at_user_ids),
        )

    @staticmethod
    def _summarize_burst_senders(items: list[_PendingMessageItem]) -> _BurstSummary:
        unique_senders: list[tuple[UserId, str]] = []
        seen_uids: set[UserId] = set()
        for it in items:
            if it.user_id not in seen_uids:
                seen_uids.add(it.user_id)
                unique_senders.append((it.user_id, it.nickname))

        if len(unique_senders) == 1:
            uid, nick = unique_senders[0]
            current_sender = f"{nick}(ID:{uid})"
            current_content = "\n".join(
                (it.display_content or "[发了一张图片/表情包]") for it in items
            )
        else:
            current_sender = "、".join(f"{nick}(ID:{uid})" for uid, nick in unique_senders)
            current_content = "\n".join(
                f"{it.nickname}(ID:{it.user_id}): {it.display_content or '[发了一张图片/表情包]'}"
                for it in items
            )

        direct_items = [it for it in items if it.is_direct]
        reply_target = direct_items[-1].message_id if direct_items else items[-1].message_id
        return _BurstSummary(
            unique_senders=unique_senders,
            current_sender=current_sender,
            current_content=current_content,
            reply_target_msg_id=reply_target,
        )

    async def _collect_quoted_and_images(
        self,
        adapter: PlatformAdapter,
        session_id: SessionId,
        items: list[_PendingMessageItem],
    ) -> tuple[str, list[PreparedImage], set[int]]:
        quoted_texts: list[str] = []
        all_image_urls: list[str] = []
        seen_reply_ids: set[int] = set()

        for it in items:
            all_image_urls.extend(it.image_urls)
            rid = it.reply_message_id
            if rid is not None and rid not in seen_reply_ids:
                seen_reply_ids.add(rid)
                q_text, q_imgs = await self._resolve_quoted_message(
                    adapter, session_id, rid, it.self_id
                )
                if q_text:
                    quoted_texts.append(q_text)
                all_image_urls.extend(q_imgs)

        prepared_images = await download_and_prepare_images(
            all_image_urls,
            self.http_client,
            max_count=self.cfg.max_images_per_request,
        )
        return "\n".join(quoted_texts), prepared_images, seen_reply_ids

    def _select_context_history(
        self,
        *,
        session_id: SessionId,
        items: list[_PendingMessageItem],
        seen_reply_ids: set[int],
        query_text: str,
        is_direct: bool,
        is_private: bool,
        has_images: bool,
    ) -> tuple[list[StoredMessage], str]:
        burst_row_ids = {it.row_id for it in items}
        max_age_sec = (
            int(self.cfg.context_max_age_hours * 3600)
            if self.cfg.context_max_age_hours > 0
            else None
        )
        fetch_limit = (
            max(self.cfg.context_limit * 2, _MIN_ATTENTION_FETCH_LIMIT)
            if self.cfg.enable_context_attention
            else self.cfg.context_limit
        )
        recent = self.memory.get_recent_messages(
            session_id,
            limit=fetch_limit + len(burst_row_ids),
            max_age_seconds=max_age_sec,
        )
        candidate_history = [m for m in recent if m.id not in burst_row_ids]

        if self.cfg.enable_context_attention and candidate_history:
            burst_at_uids = {uid for it in items for uid in it.at_user_ids}
            attn_result = self.attention.select(
                candidates=candidate_history,
                current_user_ids={it.user_id for it in items},
                mentioned_user_ids=burst_at_uids,
                quoted_message_ids=seen_reply_ids,
                owner_user_ids=self.cfg.owner_users,
                current_text=query_text,
                is_direct=is_direct,
                is_private=is_private,
                has_images=has_images,
                max_context_limit=self.cfg.context_limit,
            )
            return (
                attn_result.selected_messages,
                self.attention.format_for_prompt(attn_result, is_private=is_private),
            )
        return candidate_history[-self.cfg.context_limit :], ""

    def _build_owner_memory_context(
        self,
        *,
        session_id: SessionId,
        dm_peer_user_id: UserId,
        is_private: bool,
        active_uids: set[UserId],
        query_text: str,
    ) -> str:
        if not (self.cfg.enable_owner_memory and self.cfg.owner_users):
            return ""
        if is_private:
            if dm_peer_user_id not in self.cfg.owner_users:
                return ""
            return self.owner_memory.build_prompt_context(
                [dm_peer_user_id],
                is_private=True,
                owner_present=True,
                current_text=query_text,
            )

        owner_ids = list(self.cfg.owner_users)
        owner_nicks = list(self.memory.get_known_nicknames(session_id, owner_ids).values())
        return self.owner_memory.build_prompt_context(
            owner_ids,
            is_private=False,
            owner_present=bool(active_uids & self.cfg.owner_users),
            current_text=query_text,
            owner_nicknames=owner_nicks,
        )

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
        for idx, call in enumerate(reply_result.tool_calls):
            res = await self.actions.execute_ai_tool(
                call.name,
                call.args,
                tool_ctx,
                fallback_text=(fallback_comment if idx == 0 else ""),
            )
            if res.get("ok"):
                handled = True
        return handled

    async def _deliver_reply_and_record(
        self,
        *,
        adapter: PlatformAdapter,
        session_id: SessionId,
        items: list[_PendingMessageItem],
        summary: _BurstSummary,
        raw_reply: str,
        available_stickers: list[str],
        skill_injection: SkillPromptInjection | None,
        allow_pass: bool,
        is_direct: bool,
        is_private: bool,
        is_followup: bool,
        started_at: float,
        llm_tail: str = "",
    ) -> None:
        last_item = items[-1]
        target_id = last_item.target_id

        if allow_pass and is_pass_reply(raw_reply):
            logger.info("[%s] 随机插话命中但 AI 判断无需插嘴 ([PASS])，默默潜水", session_id)
            return

        reply_text, sticker_category = extract_sticker_tag(
            raw_reply, available_stickers, sticker_manager=self.stickers
        )
        sticker_path = self.stickers.pick_sticker(sticker_category) if sticker_category else None

        if not reply_text and (sticker_path is None or not sticker_category):
            if not is_direct and not is_private:
                logger.info("[%s] 随机插话解析结果为空，跳过本次回复", session_id)
                return
            reply_text = "呜喵？"

        disable_split = bool(adapter.capabilities.is_public_channel) or bool(
            skill_injection and skill_injection.disable_bubble_split
        )
        bubbles: list[str] = []
        if reply_text:
            if self.cfg.split_reply_bubbles and not disable_split:
                bubbles = split_human_bubbles(
                    reply_text,
                    max_bubbles=self.cfg.max_reply_bubbles,
                    strip_trailing_period=True,
                )
            else:
                bubbles = [reply_text]

        await self._wait_reply_delay(started_at, is_followup=is_followup)
        sent_msg_id: int | None = None
        for idx, bubble in enumerate(bubbles):
            if idx > 0:
                await asyncio.sleep(compute_bubble_typing_delay(bubble))
            msg_id = await self._send_via_adapter_text(
                adapter,
                target_id=target_id,
                text=bubble,
                is_private=is_private,
                reply_message_id=(
                    summary.reply_target_msg_id
                    if (idx == 0 and not is_private and is_direct)
                    else None
                ),
            )
            sent_msg_id = sent_msg_id or msg_id

        if sticker_path is not None and sticker_category:
            if bubbles:
                await asyncio.sleep(random.uniform(*_STICKER_SEND_DELAY_RANGE))
            img_msg_id = await self._send_via_adapter_image(
                adapter,
                target_id=target_id,
                image_path=sticker_path,
                is_private=is_private,
            )
            if img_msg_id is not None:
                self.stickers.mark_used(session_id, sticker_category)
            sent_msg_id = sent_msg_id or img_msg_id

        self.cooldown.mark_replied(session_id)
        self.interjection.record_bot_reply(
            session_id,
            is_direct=is_direct,
            active_window=self.cfg.active_chat_window_seconds,
            replied_user_ids=[uid for uid, _ in summary.unique_senders],
        )
        self.actions.notify_bot_replied(session_id)
        if (
            not is_private
            and not adapter.capabilities.is_public_channel
            and self.cfg.enable_windowed_listening
        ):
            self.listening_window.renew_direct_if_active(session_id, now_ts=time.time())
        self._reply_count += 1
        if not is_private and self.cfg.bot_peer_users and any(
            it.user_id in self.cfg.bot_peer_users for it in items
        ):
            rounds, tripped = self.peer_breaker.record_peer_reply(
                session_id,
                max_rounds=self.cfg.bot_peer_max_rounds,
                cooldown_seconds=self.cfg.bot_peer_cooldown_seconds,
            )
            if tripped:
                logger.info(
                    "[%s] 与友军机器人互聊已达 %d 轮上限，自动进入 %.0fs 互聊冷却",
                    session_id,
                    rounds,
                    self.cfg.bot_peer_cooldown_seconds,
                )

        joined_reply = "\n".join(bubbles)
        log_reply = " / ".join(bubbles) if len(bubbles) > 1 else joined_reply
        if sticker_category and sticker_path is not None:
            log_reply = f"{log_reply} [已发图:{sticker_category}]".strip()
        self.memory.save_message(
            session_id=session_id,
            message_id=sent_msg_id,
            user_id=last_item.self_id,
            nickname=self.cfg.bot_name,
            role="assistant",
            content=joined_reply or "（发了一张表情包）",
        )
        merged_tag = f"合并{len(items)}条/" if len(items) > 1 else ""
        preview = log_reply.replace("\n", " ")[:_LOG_REPLY_PREVIEW_CHARS]
        mode = "私聊" if is_private else ("直呼" if is_direct else "插话")
        tail_suffix = f" {llm_tail}" if llm_tail else ""
        logger.info("[%s] 回复 %s (%s%s): %s%s", session_id, summary.current_sender, merged_tag, mode, preview, tail_suffix)

    async def _flush_burst(
        self,
        session_id: SessionId,
        items: list[_PendingMessageItem],
    ) -> None:
        if not items or session_id in self._muted_sessions:
            return

        last_item = items[-1]
        adapter = last_item.adapter
        is_private = last_item.is_private
        is_direct = True if is_private else any(it.is_direct for it in items)
        is_followup = any(it.is_followup for it in items)
        started_at = last_item.received_at

        summary = self._summarize_burst_senders(items)
        speaker_cards = self._build_speaker_cards(session_id, items)

        async with self._get_session_lock(session_id):
            quoted_text, prepared_images, seen_reply_ids = await self._collect_quoted_and_images(
                adapter, session_id, items
            )
            query_text = f"{summary.current_content}\n{quoted_text}".strip()
            recent_without_current, attention_context_block = self._select_context_history(
                session_id=session_id,
                items=items,
                seen_reply_ids=seen_reply_ids,
                query_text=query_text,
                is_direct=is_direct,
                is_private=is_private,
                has_images=bool(prepared_images),
            )

            active_uids = (
                {it.user_id for it in items}
                | {uid for it in items for uid in it.at_user_ids}
                | {m.user_id for m in recent_without_current if m.role == "user"}
            )
            profiles = self.memory.get_profiles_for_users(session_id, list(active_uids))
            relations = (
                []
                if is_private
                else self.memory.get_relations_for_users(
                    session_id, list(active_uids), limit=_GROUP_RELATIONS_LIMIT
                )
            )
            owner_memory_context = (
                ""
                if adapter.capabilities.is_public_channel
                else self._build_owner_memory_context(
                    session_id=session_id,
                    dm_peer_user_id=last_item.user_id,
                    is_private=is_private,
                    active_uids=active_uids,
                    query_text=query_text,
                )
            )

            skill_injection = await self.skills.enrich_chat(
                summary.current_content,
                is_direct=is_direct,
                is_private=is_private,
            )
            suppress_casual_extras = bool(
                skill_injection and skill_injection.disable_stickers_and_tools
            )

            recent_snippet = "\n".join(
                m.content for m in recent_without_current[-_MEME_SCAN_RECENT_MESSAGES:]
            )
            meme_hits, _ = self.memes.match_text(
                f"{query_text}\n{recent_snippet}",
                session_memes=self.memory.get_session_memes(session_id),
            )
            meme_context = self.memes.format_matches_for_prompt(meme_hits)
            # 合并 Phase 5 自我知识库中的 memes（尊重 deprecated 标记并按标题去重）
            auto_memes = self.knowledge_maintainer.search(
                query_text,
                limit=3,
                include_deprecated=False,
                category="memes",
            )
            if auto_memes:
                existing_kw_lower = {
                    (getattr(m, "keyword", "") or "").strip().lower() for m in meme_hits
                }
                extra_lines = [
                    f"- {note.title}：{note.content[:120]}"
                    for note in auto_memes
                    if note.title.strip().lower() not in existing_kw_lower
                ]
                if extra_lines:
                    meme_context = (
                        f"{meme_context}\n" + "\n".join(extra_lines)
                        if meme_context
                        else "\n".join(extra_lines)
                    )

            burst_signal = self._build_physical_signal(
                session_id=session_id,
                user_id=last_item.user_id,
                text=summary.current_content,
                now_ts=int(time.time()),
                adapter=adapter,
                burst_count=len(items),
                has_images=bool(prepared_images),
                is_reply_or_followup=is_followup,
                is_direct_call=is_direct,
            )
            # 非直呼群聊真正触发插话回复时，结算一次实际互动精力消耗并刷新 last_active_ts
            if not is_direct and not is_private:
                self.state_engine.observe_signal(burst_signal, engaged=True)
            tone_cue = self.state_engine.synthesize_tone_cue(burst_signal)
            recent_timeline = self.memory.timeline.get_recent_events(limit=4)
            dynamic_tail_cue = self.dialogue_renderer.render_dynamic_tail(
                tone_cue,
                recent_timeline,
                is_public_channel=bool(adapter.capabilities.is_public_channel),
            )
            changelog_context = (
                self.changelog.format_for_prompt(limit=_CHANGELOG_PROMPT_LIMIT)
                if (is_direct and self.changelog.is_update_query(query_text))
                else ""
            )
            is_owner_dm = is_private and self._is_owner(last_item.user_id)
            self_knowledge_context = (
                self._build_self_knowledge_context(include_diary=is_owner_dm)
                if (
                    is_direct
                    and not adapter.capabilities.is_public_channel
                    and self._is_self_reflection_query(query_text)
                )
                else ""
            )
            is_question_mode = bool(
                is_direct
                and (
                    self._is_question_mode(summary.current_content)
                    or bool(self_knowledge_context)
                    or bool(changelog_context)
                )
            )

            available_stickers = (
                []
                if (suppress_casual_extras or adapter.capabilities.is_public_channel)
                else self._roll_available_stickers(session_id)
            )
            rolled_catchphrase = (
                None
                if (suppress_casual_extras or is_question_mode)
                else self.catchphrases.roll_catchphrase(session_id, self.cfg.catchphrase_probability)
            )
            allow_pass = (
                (not is_private)
                and (not is_direct)
                and (not suppress_casual_extras)
                and self.cfg.allow_ambient_pass
            )
            ai_tool_decls = (
                self.actions.get_ai_tool_declarations()
                if (
                    is_direct
                    and not suppress_casual_extras
                    and not adapter.capabilities.is_public_channel
                    and self.cfg.enable_ai_action_tools
                )
                else []
            )
            effective_skill_guidance = skill_injection.length_guidance if skill_injection else ""
            if adapter.capabilities.is_public_channel:
                public_hint = "当前为公开评论区，请用简短自然的纯文本回复，避免提及求赞、三连、关注、私信、外链或引流词。"
                effective_skill_guidance = (
                    f"{effective_skill_guidance}\n{public_hint}"
                    if effective_skill_guidance
                    else public_hint
                )

            reply_result = await self.llm.chat_reply_with_tools(
                recent_messages=recent_without_current,
                current_sender=summary.current_sender,
                current_content=summary.current_content,
                speaker_cards=speaker_cards,
                skill_context=(skill_injection.context_block if skill_injection else ""),
                skill_guidance=effective_skill_guidance,
                skill_temperature=(skill_injection.temperature if skill_injection else None),
                skill_min_output_tokens=(
                    skill_injection.min_max_output_tokens if skill_injection else 0
                ),
                meme_context=meme_context,
                images=prepared_images,
                quoted_context=quoted_text,
                profiles=profiles,
                relations=relations,
                is_direct=is_direct,
                is_private=is_private,
                allow_pass=allow_pass,
                available_stickers=available_stickers,
                catchphrase_hint=rolled_catchphrase.format_hint() if rolled_catchphrase else "",
                attention_context_block=attention_context_block,
                owner_memory_context=owner_memory_context,
                changelog_context=changelog_context,
                self_knowledge_context=self_knowledge_context,
                is_question_mode=is_question_mode,
                system_instruction_override=self.fixed_system_prefix,
                dynamic_tail_cue=dynamic_tail_cue,
                function_declarations=ai_tool_decls,
                session_id=session_id,
            )

            if await self._try_execute_tool_calls(
                adapter=adapter,
                reply_result=reply_result,
                items=items,
                current_content=summary.current_content,
                is_direct=is_direct,
                is_private=is_private,
                is_followup=is_followup,
                has_images=bool(prepared_images),
                started_at=started_at,
            ):
                return

            llm_tail = ""
            if reply_result.thinking_level and reply_result.latency_sec > 0:
                if reply_result.thinking_tokens:
                    llm_tail = f"({reply_result.thinking_level} {reply_result.latency_sec:.1f}s · 思{reply_result.thinking_tokens})"
                else:
                    llm_tail = f"({reply_result.thinking_level} {reply_result.latency_sec:.1f}s)"

            await self._deliver_reply_and_record(
                adapter=adapter,
                session_id=session_id,
                items=items,
                summary=summary,
                raw_reply=reply_result.text,
                available_stickers=available_stickers,
                skill_injection=skill_injection,
                allow_pass=allow_pass,
                is_direct=is_direct,
                is_private=is_private,
                is_followup=is_followup,
                started_at=started_at,
                llm_tail=llm_tail,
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
