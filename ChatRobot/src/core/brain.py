"""机器人核心大脑（全平台共用，基于命名空间会话/用户 ID 与可插拔技能架构）。

统一接收来自任意外设适配器的标准化消息，完成指令路由、记忆持久化、上下文注意力筛选、
主人全局记忆注入、可插拔领域技能检索、多模态对话与多气泡拟人回复，不依赖任何特定平台协议或特定游戏硬编码。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from actions import ActionContext, ActionRegistry, FeedBotAction
from core.brain_dispatch import dispatch_private_message
from core.config import Settings
from core.identifiers import (
    DESKTOP_OWNER_USER_ID,
    DESKTOP_PLATFORM,
    ExternalMessageId,
    ExternalMessageIdInput,
    SessionId,
    UserId,
    extract_platform,
    extract_raw_id,
    is_owner_dm,
    normalize_user_id,
)
from core.knowledge import KnowledgeBase
from core.llm import ChatReplyResult
from core.llm_error_reporter import LLMErrorEvent
from core.media import download_and_prepare_images
from core.perception import format_ocr_background_caption
from core.persona import ProactiveDecision
from core.persona.affect_flavors import AffectStimulus, apply_affect_stimuli
from core.pipeline import PendingMessageItem as _PendingMessageItem
from core.pipeline.deps import PipelineDeps
from core.pipeline.execute import execute_deferred_tool_calls
from core.protocol import (
    ChannelAdapter,
    IncomingMessage,
    SendOutcome,
    SendStatus,
)
from core.wiring import (
    ActionRegistryFactory,
    BrainWiringCallbacks,
    InstanceNotReadyError,
    SkillRegistryFactory,
    build_brain_components,
)
from platform_constants import BILI_PLATFORM_NAME, DEFAULT_IM_PLATFORM
from skills import SkillRegistry, VideoWatcherSkill
from skills.video_watcher.protocols import VideoSourceClient

logger = logging.getLogger("jiqimao.brain")

# === 运行时缓存与拟人交互常数 ===
_AUTO_CAPTION_MAX_IMAGES: int = 2

__all__ = [
    "BotBrain",
    "InstanceNotReadyError",
]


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
        self.cfg = cfg
        c = build_brain_components(
            cfg,
            callbacks=self._build_wiring_callbacks(),
            video_source_client=video_source_client,
            action_registry=action_registry,
            skill_registry=skill_registry,
            action_registry_factory=action_registry_factory,
            skill_registry_factory=skill_registry_factory,
        )
        self.active_instance_id = c.active_instance_id
        self.instance_manager = c.instance_manager
        self.sealed_snapshot = c.sealed_snapshot
        self.instance_dir = c.instance_dir
        self.memory = c.memory
        self.runtime_ctx = c.runtime_ctx
        self.privacy_membrane = c.privacy_membrane
        self.llm = c.llm
        self.dialogue_renderer = c.dialogue_renderer
        self.fixed_system_prefix = c.fixed_system_prefix
        self.state_engine = c.state_engine
        self.interest_service = c.interest_service
        self.reflection_service = c.reflection_service
        self.lifecycle_scheduler = c.lifecycle_scheduler
        self.knowledge_maintainer = c.knowledge_maintainer
        self.cooldown = c.cooldown
        self.interjection = c.interjection
        self.peer_breaker = c.peer_breaker
        self.listening_window = c.listening_window
        self.attention = c.attention
        self.attention_keywords = c.attention_keywords
        self.stickers = c.stickers
        self.sticker_ocr_cache = c.sticker_ocr_cache
        self.local_perception = c.local_perception
        self.foods = c.foods
        self.persona_lore = c.persona_lore
        self.catchphrases = c.catchphrases
        self.memes = c.memes
        self.changelog = c.changelog
        self.http_client = c.http_client
        self.telemetry_writer = c.telemetry_writer
        self.skills = c.skills
        self._sc_guide_skill = c.sc_guide_skill
        self._video_watcher_skill = c.video_watcher_skill
        self.actions = c.actions
        self.execution_guard = c.execution_guard
        self.auto_web_search = c.auto_web_search
        self.expression_planner = c.expression_planner
        self._reply_pipeline = c.reply_pipeline
        self._active_flush_tasks_by_session: dict[SessionId, set[asyncio.Task[Any]]] = {}
        self.debouncer = c.debouncer
        self.global_attention = c.global_attention
        self._runtime = self.runtime_ctx.runtime
        self._bg_tasks = self._runtime.bg_tasks
        self._session_locks = self._runtime.session_locks
        self._bot_sent_msg_ids = self._runtime.bot_sent_msg_ids
        self._seen_event_msg_queue = self._runtime.seen_event_msg_queue
        self._seen_event_msg_set = self._runtime.seen_event_msg_set
        self._learning_scheduler = c.learning_scheduler
        self._trigger_policy = c.trigger_policy
        self._wake_probe_stop_event: asyncio.Event | None = None
        self._wake_probe_task: asyncio.Task[Any] | None = None
        self._lifecycle_bootstrapped: bool = False
        self.memory_approval_service = c.memory_approval_service
        self.desktop_service = c.desktop_service
        self.growth = c.growth
        self.owner_memory = c.owner_memory
        self.commands = c.commands

    def _build_wiring_callbacks(self) -> BrainWiringCallbacks:
        return BrainWiringCallbacks(
            host=self,
            make_bg_structured_caller=self._make_bg_structured_caller,
            feed_bot_callback=self._feed_bot_callback,
            on_config_reloaded=self._sync_reloaded_config,
            trigger_bili_browse=lambda: self.run_bili_auto_browse_tick(force=True),
            notify_owners_text=self.notify_owners_text,
            notify_owners_on_llm_error=self._notify_owners_on_llm_error,
            noop_send_text=self._noop_send_text,
            on_reply_increment=self._inc_reply_count,
            spawn_task=self._spawn_task,
            maybe_comment_on_bili_browse=self._maybe_comment_on_bili_browse,
            on_debouncer_flush=self._on_debouncer_flush,
            video_watcher_getter=lambda: self.video_watcher,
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

    def get_session_lock(self, session_id: SessionId) -> asyncio.Lock:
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

    async def send_via_adapter_text_with_outcome(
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

    async def send_via_adapter_image_with_outcome(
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
            get_session_lock=self.get_session_lock,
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

    # === DesktopBridgePorts 薄委托实现（全部业务逻辑已迁至 DesktopBridgeService / MemoryApprovalService） ===
    @property
    def canonical_owner_user_id(self) -> UserId:
        return self.desktop_service.canonical_owner_user_id

    def get_desktop_state_payload(self) -> Mapping[str, Any]:
        return self.desktop_service.get_desktop_state_payload()

    def get_desktop_dashboard_payload(self) -> Mapping[str, Any]:
        return self.desktop_service.get_desktop_dashboard_payload()

    def get_desktop_token_budget_payload(self) -> Mapping[str, Any]:
        return self.desktop_service.get_desktop_token_budget_payload()

    def get_desktop_provider_health_payload(self) -> Mapping[str, Any]:
        return self.desktop_service.get_desktop_provider_health_payload()

    def get_desktop_micro_state_inputs(self) -> Mapping[str, Any]:
        return self.desktop_service.get_desktop_micro_state_inputs()

    def get_desktop_doctor_summary(self) -> Mapping[str, Any]:
        return self.desktop_service.get_desktop_doctor_summary()

    def feed_pet(
        self,
        food_name: str | None = None,
        *,
        feeder_user_id: UserId | None = None,
    ) -> Mapping[str, Any]:
        return self.desktop_service.feed_pet(food_name, feeder_user_id=feeder_user_id)

    def record_desktop_touch(
        self,
        *,
        zone: str,
        gesture: str,
        now_ts: int | None = None,
    ) -> Mapping[str, Any]:
        return self.desktop_service.record_desktop_touch(zone=zone, gesture=gesture, now_ts=now_ts)

    def list_pending_memory_candidates(self, *, limit: int = 20) -> Sequence[Mapping[str, Any]]:
        return self.desktop_service.list_pending_memory_candidates(limit=limit)

    def approve_memory_candidate(
        self,
        candidate_id: int,
        *,
        operator_user_id: UserId | None = None,
    ) -> Mapping[str, Any]:
        return self.desktop_service.approve_memory_candidate(
            candidate_id, operator_user_id=operator_user_id
        )

    def reject_memory_candidate(
        self,
        candidate_id: int,
        *,
        operator_user_id: UserId | None = None,
    ) -> Mapping[str, Any]:
        return self.desktop_service.reject_memory_candidate(
            candidate_id, operator_user_id=operator_user_id
        )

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
        return await execute_deferred_tool_calls(
            PipelineDeps(self),
            adapter=adapter,
            reply_result=reply_result,
            items=items,
            current_content=current_content,
            is_direct=is_direct,
            is_private=is_private,
            is_followup=is_followup,
            has_images=has_images,
            started_at=started_at,
            turn_id=turn_id,
        )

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
