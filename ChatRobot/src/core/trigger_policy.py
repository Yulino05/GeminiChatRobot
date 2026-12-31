"""群聊触发判定、物理信号构造与节律辅助协作器（从 BotBrain 抽离）。"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.brain_dispatch import process_private_ingress_living_memory
from core.identifiers import (
    ExternalMessageId,
    ExternalMessageIdInput,
    SessionId,
    UserId,
    extract_raw_id,
    is_owner_dm,
    normalize_external_message_id,
)
from core.listening_window import BufferedTextItem
from core.memory.living_memory_store import compute_content_hash
from core.memory.timeline_store import TimelineRepository
from core.pacing import should_trigger_reply
from core.persona import PhysicalSignal
from core.protocol import ChannelAdapter, IncomingMessage
from core.runtime_context import RuntimeContext
from platform_constants import QQ_PLATFORM_NAME

if TYPE_CHECKING:
    from core.brain import BotBrain

logger = logging.getLogger("jiqimao.brain")

_RECENT_HISTORY_FOR_BOT_TEXTS: int = 8
_RECENT_BOT_TEXTS_LIMIT: int = 2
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
class _TriggerDecision:
    """群消息触发评估结果。"""

    should_queue: bool
    is_direct: bool
    debounce_delay: float
    interject_mode: str = ""
    attn_score: float | None = None
    eff_prob: float = 0.0


class TriggerPolicy:
    """负责物理信号采集、触发概率/注意力仲裁、延迟等待、引用判定与 @ 提及补全。"""

    def __init__(
        self,
        brain: BotBrain,
        *,
        runtime_ctx: RuntimeContext | None = None,
    ) -> None:
        self._brain = brain
        self._runtime_ctx = (
            runtime_ctx if runtime_ctx is not None else RuntimeContext.from_host(brain)
        )

    def compute_interest_hit_score(self, text: str) -> float:
        lowered = (text or "").lower()
        if not lowered:
            return 0.0
        best = 0.0
        for item in self._brain.memory.interests.list_interests(limit=50, min_score=60.0):
            if item.topic and item.topic.lower() in lowered:
                best = max(best, item.score)
        return best

    def build_physical_signal(
        self,
        *,
        session_id: SessionId,
        user_id: UserId,
        text: str,
        now_ts: int,
        adapter: ChannelAdapter,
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
            image_or_sticker_ratio=(
                1.0 if has_images and not (text or "").strip() else (0.5 if has_images else 0.0)
            ),
            is_reply_or_followup=is_reply_or_followup,
            interest_hit_score=self.compute_interest_hit_score(text),
            is_owner_dm=is_owner_dm(session_id, self._brain.cfg.owner_users),
            is_public_channel=bool(adapter.capabilities.is_public_channel),
            is_direct_call=is_direct_call,
            is_command=is_command,
        )

    async def wait_reply_delay(
        self,
        started_at: float,
        *,
        is_followup: bool = False,
    ) -> None:
        cfg = self._brain.cfg
        cfg_low, cfg_high = cfg.reply_delay_range
        if cfg_high <= 0:
            return
        if is_followup:
            fu_low, fu_high = cfg.followup_delay_range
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

    def is_reply_to_bot(
        self,
        session_id: SessionId,
        reply_message_id: ExternalMessageIdInput,
        self_id: UserId,
    ) -> bool:
        normalized_reply_id = normalize_external_message_id(reply_message_id)
        if normalized_reply_id is None:
            return False
        b = self._brain
        if normalized_reply_id in self._runtime_ctx.runtime.bot_sent_msg_ids:
            return True
        stored = b.memory.get_message_by_platform_id(session_id, normalized_reply_id)
        return stored is not None and (stored.role == "assistant" or stored.user_id == self_id)

    def effective_debounce_delay(self, is_followup: bool) -> float:
        normal = self._brain.cfg.message_debounce_seconds
        if not is_followup:
            return normal
        return min(normal, self._brain.cfg.followup_debounce_seconds)

    def enrich_at_mentions(
        self,
        session_id: SessionId,
        content: str,
        at_user_ids: list[UserId],
    ) -> str:
        if not content or not at_user_ids:
            return content
        known = self._brain.memory.get_known_nicknames(session_id, at_user_ids)
        enriched = content
        for uid, nick in known.items():
            raw_uid = extract_raw_id(uid)
            enriched = enriched.replace(f"@{uid}", f"@{nick}(ID:{uid})")
            if raw_uid and f"@{raw_uid}" in enriched:
                enriched = enriched.replace(f"@{raw_uid}", f"@{nick}(ID:{uid})")
        return enriched

    def decide_group_trigger(
        self,
        *,
        msg: IncomingMessage,
        adapter: ChannelAdapter,
        meme_hits: list[Any],
        meme_auto_trigger: bool,
        is_direct_signal: bool,
        is_reply_to_bot: bool,
        debounce_delay: float,
    ) -> _TriggerDecision:
        b = self._brain
        attn_score: float | None = None
        eff_prob = 0.0

        signal = self.build_physical_signal(
            session_id=msg.session_id,
            user_id=msg.user_id,
            text=msg.text,
            now_ts=msg.created_at,
            adapter=adapter,
            has_images=bool(msg.image_urls),
            is_reply_or_followup=is_reply_to_bot,
            is_direct_call=is_direct_signal,
        )
        state_gate = b.state_engine.evaluate_response_gate(signal)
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

        delay_multiplier = 1.0
        if meme_auto_trigger:
            trigger = b.cooldown.can_reply(msg.session_id, is_direct=True)
            is_direct = True
            interject_mode = "热梗触发"
        else:
            base_prob = b.cfg.get_reply_probability(msg.session_id)
            eff_prob, cd_scale, interject_mode = b.interjection.compute_effective_probability(
                group_id=msg.session_id,
                base_probability=base_prob,
                is_owner=b._is_owner(msg.user_id),
                idle_multiplier=b.cfg.idle_reply_multiplier,
                owner_multiplier=b.cfg.owner_reply_multiplier,
                streak_multiplier=b.cfg.streak_reply_multiplier,
                active_window=b.cfg.active_chat_window_seconds,
                max_ambient_streak=b.cfg.max_consecutive_ambient_replies,
            )
            # 上游状态机调制：对概率与冷却缩放施加钳制（冷却倍率限定 [0.5, 3.0]）
            eff_prob = max(0.0, min(1.0, eff_prob * state_gate.threshold_multiplier))
            cd_scale = max(0.5, min(3.0, cd_scale * state_gate.cooldown_multiplier))

            if b.cfg.enable_attention_activation and base_prob > 0 and not is_direct_signal:
                in_win, streak = b.interjection.get_streak_state(
                    msg.session_id, b.cfg.active_chat_window_seconds
                )
                is_replied_user, secs_since_reply = b.interjection.get_reply_affinity(
                    msg.session_id, msg.user_id, b.cfg.active_chat_window_seconds
                )
                recent_bot_texts: list[str] = []
                if in_win:
                    recent_msgs = b.memory.get_recent_messages(
                        msg.session_id, limit=_RECENT_HISTORY_FOR_BOT_TEXTS
                    )
                    recent_bot_texts = [
                        m.content for m in recent_msgs if m.role == "assistant" and m.content
                    ][-_RECENT_BOT_TEXTS_LIMIT:]
                merged_kw_rules = b.interest_service.merge_with_attention_rules(
                    b.attention_keywords.load_rules()
                )
                act = b.attention.evaluate_activation(
                    text=msg.text,
                    has_images=bool(msg.image_urls),
                    base_probability=base_prob,
                    dynamic_probability=eff_prob,
                    dynamic_cooldown_scale=cd_scale,
                    dynamic_mode=interject_mode,
                    is_owner=b._is_owner(msg.user_id),
                    in_active_window=in_win,
                    ambient_streak=streak,
                    max_ambient_streak=b.cfg.max_consecutive_ambient_replies,
                    keyword_rules=merged_kw_rules,
                    recent_bot_texts=recent_bot_texts,
                    meme_hits_count=len(meme_hits),
                    wake_threshold=b.cfg.attention_wake_threshold,
                    is_replied_user=is_replied_user,
                    seconds_since_bot_reply=secs_since_reply,
                )
                eff_prob = act.effective_probability
                cd_scale = max(0.5, min(3.0, act.cooldown_scale * state_gate.cooldown_multiplier))
                interject_mode = act.mode_label
                attn_score = act.score

            global_attention = getattr(b, "global_attention", None)
            if global_attention is not None and not is_direct_signal and not meme_auto_trigger:
                mod = global_attention.compute_modulation(msg.session_id)
                eff_prob = max(0.0, min(1.0, eff_prob * mod.prob_multiplier))
                delay_multiplier = mod.delay_multiplier

            trigger, is_direct = should_trigger_reply(
                parsed=msg,
                bot_aliases=b.cfg.bot_aliases,
                random_probability=eff_prob,
                cooldown=b.cooldown,
                cooldown_scale=cd_scale,
                is_reply_to_bot=is_reply_to_bot,
            )

        modulated_delay = debounce_delay if is_direct else debounce_delay * delay_multiplier
        if not trigger:
            if is_direct:
                rem = b.cooldown.remaining_seconds(msg.session_id, is_direct=True)
                delayed = max(debounce_delay, rem)
                logger.info(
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
                debounce_delay=modulated_delay,
                interject_mode=interject_mode,
                attn_score=attn_score,
                eff_prob=eff_prob,
            )

        return _TriggerDecision(
            should_queue=True,
            is_direct=is_direct,
            debounce_delay=modulated_delay,
            interject_mode=interject_mode,
            attn_score=attn_score,
            eff_prob=eff_prob,
        )

    @staticmethod
    def is_self_reflection_query(text: str) -> bool:
        clean = (text or "").strip()
        return bool(clean) and any(cue in clean for cue in _SELF_REFLECTION_QUERY_CUES)

    @staticmethod
    def is_question_mode(text: str) -> bool:
        clean = (text or "").strip()
        return bool(clean) and any(cue in clean for cue in _QUESTION_MODE_CUES)

    def build_self_knowledge_context(self, *, include_diary: bool = False) -> str:
        """0 Token 拉取真实日记（仅主人私聊）、活跃兴趣与自我知识笔记，供自省/学习提问如实作答。"""
        b = self._brain
        living = getattr(b.memory, "living", None)
        is_note_tombstoned = getattr(living, "is_knowledge_note_tombstoned", None)
        is_tombstoned = getattr(living, "is_tombstoned", None)

        interests = b.memory.interests.list_interests(limit=6, min_score=40.0)
        interest_lines = (
            [
                f"- {it.topic}（兴趣分 {it.score:.0f}"
                f"{'，看法：' + it.stance_note if it.stance_note else ''}）"
                for it in interests
            ]
            if interests
            else ["- （暂无：最近还没培养出明显的新兴趣）"]
        )
        raw_notes = b.knowledge_maintainer.load_all_notes(include_deprecated=False)
        if callable(is_note_tombstoned):
            raw_notes = [
                n for n in raw_notes if not is_note_tombstoned(n.id, n.content, title=n.title)
            ]
        notes = sorted(
            raw_notes,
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
            recent_events = b.memory.timeline.get_recent_events(limit=12)
            if not isinstance(b.memory.timeline, TimelineRepository) and callable(is_tombstoned):
                filtered_events = []
                for ev in recent_events:
                    summary = str(ev.first_person_summary or "").strip()
                    c_hash = compute_content_hash(summary) if summary else None
                    if is_tombstoned(
                        target_table="self_timeline",
                        target_id=str(ev.id),
                        content_hash=c_hash,
                    ):
                        continue
                    filtered_events.append(ev)
                recent_events = filtered_events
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

    def build_owner_memory_context(
        self,
        *,
        session_id: SessionId,
        dm_peer_user_id: UserId,
        is_private: bool,
        active_uids: set[UserId],
        query_text: str,
    ) -> str:
        b = self._brain
        if not (b.cfg.enable_owner_memory and b.cfg.owner_users):
            return ""
        if is_private:
            if dm_peer_user_id not in b.cfg.owner_users:
                return ""
            return b.owner_memory.build_prompt_context(
                [dm_peer_user_id], is_private=True, owner_present=True, current_text=query_text
            )
        owner_ids = list(b.cfg.owner_users)
        owner_nicks = list(b.memory.get_known_nicknames(session_id, owner_ids).values())
        return b.owner_memory.build_prompt_context(
            owner_ids,
            is_private=False,
            owner_present=bool(active_uids & b.cfg.owner_users),
            current_text=query_text,
            owner_nicknames=owner_nicks,
        )

    def activate_direct_window_and_backfill(self, session_id: SessionId, *, now_ts: float) -> int:
        """开启/续期直呼 5 分钟常驻窗口，并将静默微缓存以纯文本形式补写进短期上下文（绝不触发识图/画像/学习计数）。"""
        b = self._brain
        buffered = b.listening_window.activate_direct(session_id, now_ts=now_ts)
        for item in buffered:
            b.memory.save_message(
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

    async def handle_group_incoming(self, msg: IncomingMessage, adapter: ChannelAdapter) -> None:
        from core.commands import CommandContext

        b = self._brain
        ctx = self._runtime_ctx
        allow_public_at = bool(adapter.capabilities.is_public_channel and msg.is_at_bot)
        if not allow_public_at and msg.session_id not in b.cfg.allowed_groups:
            if msg.session_id not in ctx.seen_unallowed_groups:
                ctx.seen_unallowed_groups.add(msg.session_id)
                hint_id = msg.target_id if msg.platform == QQ_PLATFORM_NAME else msg.session_id
                logger.info(
                    "收到未在白名单中的群消息 session=%s (发送者: %s)，已默认拒绝；如需启用请将 %s 加入 .env 的 ALLOWED_GROUPS",
                    msg.session_id,
                    msg.nickname,
                    hint_id,
                )
            return

        is_public = bool(adapter.capabilities.is_public_channel)
        display_content = (
            self.enrich_at_mentions(msg.session_id, msg.display_content, msg.at_user_ids)
            if (msg.at_user_ids and not is_public)
            else msg.display_content
        )
        use_window_gate = (not is_public) and b.cfg.enable_windowed_listening
        window_now_ts = time.time()
        event_ts = float(msg.created_at if msg.created_at else window_now_ts)

        if not is_public:

            async def _cmd_send_text(**kwargs: Any) -> ExternalMessageId | None:
                return await b._send_via_adapter_text(adapter, **kwargs)

            async def _cmd_resolve_quoted(rid: ExternalMessageIdInput) -> str:
                text, _ = await b._resolve_quoted_message(adapter, msg.session_id, rid, msg.self_id)
                return text

            if await b.commands.handle(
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
                    reply_message_id=msg.reply_message_id,
                    send_text=_cmd_send_text,
                    resolve_quoted_text=_cmd_resolve_quoted,
                )
            ):
                if use_window_gate:
                    self.activate_direct_window_and_backfill(msg.session_id, now_ts=window_now_ts)
                return

        session_memes = [] if is_public else b.memory.get_session_memes(msg.session_id)
        meme_hits, meme_auto_trigger = b.memes.match_text(msg.text, session_memes=session_memes)
        called_by_name = any(alias and alias in msg.text for alias in b.cfg.bot_aliases)
        is_reply_to_bot = self.is_reply_to_bot(msg.session_id, msg.reply_message_id, msg.self_id)
        is_direct_signal = msg.is_at_bot or called_by_name or meme_auto_trigger or is_reply_to_bot

        if use_window_gate:
            if is_direct_signal:
                self.activate_direct_window_and_backfill(msg.session_id, now_ts=window_now_ts)
            else:
                st = b.state_engine.advance_time(int(event_ts), update_last_active=False)
                in_rest = b.state_engine.is_in_rest_period(int(event_ts))
                allowed, _listen_mode = b.listening_window.evaluate_ambient(
                    msg.session_id,
                    st.activity_mode,
                    window_now_ts,
                    energy=st.energy,
                    social_battery=st.social_battery,
                    in_rest=in_rest,
                )
                if not allowed:
                    b.listening_window.buffer_dormant_message(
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

        if not is_public:
            b.memory.upsert_user_profile(
                session_id=msg.session_id, user_id=msg.user_id, nickname=msg.nickname, memo=None
            )
        row_id = b.memory.save_message(
            session_id=msg.session_id,
            message_id=msg.message_id,
            user_id=msg.user_id,
            nickname=msg.nickname,
            role="user",
            content=display_content or "[图片/表情包]",
            image_urls=msg.image_urls,
            created_at=msg.created_at,
        )
        if b.cfg.auto_caption_images and msg.image_urls:
            b._spawn_task(
                b._caption_message_background(row_id, msg.image_urls, session_id=msg.session_id)
            )
        b.growth.maybe_schedule(msg.session_id)
        b._learning_scheduler.record_group_learning_activity(msg.session_id, display_content)
        if msg.session_id in ctx.muted_sessions:
            return

        is_peer_bot = msg.user_id in b.cfg.bot_peer_users
        peer_min_delay = 0.0
        if is_peer_bot:
            peer_allowed, peer_min_delay, peer_reason = b.peer_breaker.evaluate_peer_message(
                msg.session_id,
                max_rounds=b.cfg.bot_peer_max_rounds,
                round_interval_range=b.cfg.bot_peer_round_interval_range,
                cooldown_seconds=b.cfg.bot_peer_cooldown_seconds,
            )
            if not peer_allowed:
                logger.info(
                    "[%s] 友军机器人(%s)互聊熔断拦截 (%s，剩余冷却=%.0fs)，仅记录上下文不回复",
                    msg.session_id,
                    msg.user_id,
                    peer_reason,
                    b.peer_breaker.remaining_cooldown(msg.session_id),
                )
                return
        else:
            b.peer_breaker.on_human_message(msg.session_id)

        b.state_engine.observe_signal(
            self.build_physical_signal(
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
        if not is_public and not is_peer_bot:
            living_repo = getattr(b.memory, "living", None)
            if living_repo is not None:
                try:
                    living_repo.record_relation_interaction(
                        msg.session_id,
                        msg.user_id,
                        now_ts=msg.created_at,
                    )
                except Exception as exc:
                    logger.debug("更新群聊关系状态失败（已忽略）: %s", exc)
                process_private_ingress_living_memory(
                    living_repo=living_repo,
                    msg=msg,
                    adapter=adapter,
                    source_message_id=row_id,
                    is_owner_dm_session=False,
                    is_ally_bot=is_peer_bot,
                    now_ts=msg.created_at,
                )
        is_followup = b.interjection.is_in_active_window(
            msg.session_id, b.cfg.active_chat_window_seconds
        )
        debounce_delay = max(
            self.effective_debounce_delay(is_followup or is_reply_to_bot), peer_min_delay
        )
        has_pending = b.debouncer.has_pending(msg.session_id)

        if not is_peer_bot and not is_public:
            action_ctx = b._build_action_context(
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
            if b.actions.dispatch(action_ctx):
                return

        if has_pending:
            pending_users = {it.user_id for it in b.debouncer.peek_items(msg.session_id)}
            if msg.user_id in pending_users or is_direct_signal:
                b.debouncer.push(
                    msg.session_id,
                    b._reply_pipeline.make_pending_item(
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

        decision = self.decide_group_trigger(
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
                logger.info(
                    "[%s] 动态插话命中 (%s, 有效概率=%.0f%%)",
                    msg.session_id,
                    decision.interject_mode,
                    decision.eff_prob * 100,
                )
        b.debouncer.push(
            msg.session_id,
            b._reply_pipeline.make_pending_item(
                adapter,
                msg,
                display_content,
                row_id,
                decision.is_direct,
                is_followup=is_followup or is_reply_to_bot,
            ),
            delay_override=decision.debounce_delay,
        )
