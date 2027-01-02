"""群聊与私聊斜杠指令主路由器（CommandHandler + CommandContext + 基础指令）。"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from actions import ActionRegistry
from core.changelog_tool import ChangelogManager
from core.commands.admin_cmds import AdminCommandsMixin
from core.commands.bili_cmds import BilibiliCommandsMixin
from core.commands.memory_cmds import MemoryCommandsMixin
from core.config import Settings
from core.content_assets import (
    CatchphraseManager,
    FoodLexiconManager,
    MemeManager,
    StickerManager,
)
from core.identifiers import (
    ExternalMessageId,
    ExternalMessageIdInput,
    SessionId,
    UserId,
    normalize_external_message_id,
    normalize_session_id,
    normalize_user_id,
)
from core.llm import ModelGateway
from core.memory import MemoryApprovalService, MemoryStore
from core.owner_memory import OwnerMemoryService
from core.pacing import DynamicInterjectionTracker, MessageDebouncer, extract_command_text
from core.profile_growth import ProfileGrowthService
from skills import SkillCommandContext, SkillRegistry


@dataclass
class CommandContext:
    session_id: SessionId
    target_id: str
    user_id: UserId
    self_id: UserId
    message_id: ExternalMessageIdInput
    nickname: str
    text: str
    at_user_ids: list[UserId]
    is_private: bool
    is_at_bot: bool = False
    is_public_channel: bool = False
    reply_message_id: ExternalMessageIdInput = None
    send_text: Callable[..., Awaitable[ExternalMessageId | None]] | None = None
    resolve_quoted_text: Callable[[ExternalMessageIdInput], Awaitable[str]] | None = None

    def __post_init__(self) -> None:
        self.session_id = normalize_session_id(self.session_id, is_private=self.is_private)
        self.target_id = str(self.target_id)
        self.user_id = normalize_user_id(self.user_id)
        self.self_id = normalize_user_id(self.self_id)
        self.at_user_ids = [normalize_user_id(u) for u in self.at_user_ids]
        self.message_id = normalize_external_message_id(self.message_id)
        self.reply_message_id = normalize_external_message_id(self.reply_message_id)


class CommandHandler(MemoryCommandsMixin, AdminCommandsMixin, BilibiliCommandsMixin):
    def __init__(
        self,
        *,
        cfg: Settings,
        memory: MemoryStore,
        llm: ModelGateway,
        skills: SkillRegistry,
        stickers: StickerManager,
        catchphrases: CatchphraseManager,
        memes: MemeManager,
        interjection: DynamicInterjectionTracker,
        debouncer: MessageDebouncer[Any],
        actions: ActionRegistry,
        growth: ProfileGrowthService,
        owner_memory: OwnerMemoryService,
        changelog: ChangelogManager,
        muted_sessions: set[SessionId],
        send_text: Callable[..., Awaitable[ExternalMessageId | None]],
        get_runtime_stats: Callable[[], tuple[int, int]],
        on_reply_increment: Callable[[], None],
        state_engine: Any = None,
        instance_id: str = "",
        foods: FoodLexiconManager | None = None,
        feed_bot: Callable[[str, SessionId], dict[str, Any]] | None = None,
        on_config_reloaded: Callable[[], None] | None = None,
        get_adapter: Callable[[str], Any] | None = None,
        trigger_bili_browse: Callable[[], Awaitable[Any]] | None = None,
        notify_owners_text: Callable[[str], Awaitable[bool]] | None = None,
        listening_window: Any = None,
        auto_web_search: Any = None,
        get_offline_gap_detected: Callable[[], bool] | None = None,
        approval_service: MemoryApprovalService | None = None,
    ) -> None:
        self.cfg = cfg
        self.memory = memory
        self.llm = llm
        self.skills = skills
        self.stickers = stickers
        self.catchphrases = catchphrases
        self.memes = memes
        self.foods = foods or FoodLexiconManager(cfg.foods_path)
        self._feed_bot = feed_bot
        self._on_config_reloaded = on_config_reloaded
        self._get_adapter = get_adapter
        self._trigger_bili_browse = trigger_bili_browse
        self._notify_owners_text = notify_owners_text
        self._listening_window = listening_window
        self._auto_web_search = auto_web_search
        self._get_offline_gap_detected = get_offline_gap_detected
        self._approval_service = approval_service or MemoryApprovalService(memory)
        self.interjection = interjection
        self.debouncer = debouncer
        self.actions = actions
        self.growth = growth
        self.owner_memory = owner_memory
        self.changelog = changelog
        self._muted_sessions = muted_sessions
        self._send_text = send_text
        self._get_runtime_stats = get_runtime_stats
        self._on_reply_increment = on_reply_increment
        self._state_engine = state_engine
        self._instance_id = instance_id

    def _is_owner(self, user_id: UserId) -> bool:
        return normalize_user_id(user_id) in self.cfg.owner_users

    def _is_admin(self, user_id: UserId) -> bool:
        uid = normalize_user_id(user_id)
        return uid in self.cfg.admin_users or uid in self.cfg.owner_users

    def _build_single_speaker_card(self, ctx: CommandContext, is_admin: bool) -> str:
        profile = self.memory.get_user_profile(ctx.session_id, ctx.user_id)
        memo = profile.memo if (profile and profile.memo) else "暂无"
        role_label = (
            "主人"
            if self._is_owner(ctx.user_id)
            else ("管理员" if is_admin else ("好友" if ctx.is_private else "群友"))
        )
        return f"- 昵称：{ctx.nickname} | ID：{ctx.user_id} | 身份：{role_label} | 备注：{memo}"

    async def _reply(self, ctx: CommandContext, text: str) -> ExternalMessageId | None:
        sender = ctx.send_text or self._send_text
        return await sender(
            target_id=ctx.target_id,
            text=text,
            is_private=ctx.is_private,
            reply_message_id=(None if ctx.is_private else ctx.message_id),
        )

    async def handle(self, ctx: CommandContext) -> bool:
        """尝试解析并处理斜杠指令；命中并处理返回 True。公开评论渠道一律不响应斜杠指令。"""
        if ctx.is_public_channel:
            return False
        cmd = extract_command_text(
            ctx.text,
            self.cfg.command_prefix,
            allow_bare=(ctx.is_private or ctx.is_at_bot),
        )
        if not cmd:
            return False

        pfx = f"{self.cfg.command_prefix} " if self.cfg.command_prefix else ""
        if await self._handle_memory_approval_commands(ctx, cmd, pfx):
            return True
        if await self._handle_owner_dashboard_command(ctx, cmd, pfx):
            return True

        is_admin = self._is_admin(ctx.user_id)

        if await self._handle_help(ctx, cmd, pfx, is_admin):
            return True
        if await self._handle_changelog_query(ctx, cmd):
            return True
        if await self._handle_feed_command(ctx, cmd, pfx):
            return True

        skill_ctx = SkillCommandContext(
            session_id=ctx.session_id,
            target_id=ctx.target_id,
            user_id=ctx.user_id,
            self_id=ctx.self_id,
            message_id=ctx.message_id,
            nickname=ctx.nickname,
            is_private=ctx.is_private,
            is_admin=is_admin,
            command_prefix=self.cfg.command_prefix,
            speaker_card=self._build_single_speaker_card(ctx, is_admin),
            reply=lambda text: self._reply(ctx, text),
            on_reply_increment=self._on_reply_increment,
        )
        if await self.skills.dispatch_command(cmd, skill_ctx):
            return True

        if await self._handle_summary(ctx, cmd):
            return True
        if await self._handle_bili_user_commands(ctx, cmd, pfx):
            return True
        if await self._handle_profile_commands(ctx, cmd, pfx, is_admin):
            return True
        if await self._handle_meme_commands(ctx, cmd, pfx, is_admin):
            return True
        if await self._handle_owner_memory_commands(ctx, cmd, pfx):
            return True
        if await self._handle_admin_commands(ctx, cmd, pfx, is_admin):
            return True
        return False

    @staticmethod
    def _split_cmd(cmd: str) -> tuple[str, str]:
        """将斜杠指令拆分为 (小写命令头, 保留原大小写的剩余参数)。"""
        parts = cmd.strip().split(maxsplit=1)
        head = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        return head, rest

    async def _handle_help(self, ctx: CommandContext, cmd: str, pfx: str, is_admin: bool) -> bool:
        head, rest = self._split_cmd(cmd)
        if head not in {"/帮助", "/help"}:
            return False

        if rest.lower() in {"管理", "admin"}:
            if not is_admin:
                await self._reply(ctx, "呜喵，这个管理指令只有管理员才能用哦~")
                return True
            skill_admin = self.skills.collect_admin_commands(pfx)
            lines = [
                f"【{self.cfg.bot_name} 管理员运维指令】",
                f"- 会话控制：{pfx}/静音 | {pfx}/恢复 | {pfx}/清空上下文",
                f"- 状态与精力：{pfx}/状态 [详细] | {pfx}/猫薄荷",
                f"- 档案与热梗：{pfx}/档案 [记/忘/关系/忘关系/提炼]（快捷：{pfx}/记住） | {pfx}/梗 [学/忘]",
                f"- 白名单管理：{pfx}/白名单 [加群/删群/加私聊/删私聊/加友军/删友军 <ID>]",
                f"- B 站运维：{pfx}/b站 [状态/待审/通过/拒绝/只读/恢复/演练/刷]",
            ]
            if skill_admin:
                lines.append(f"- 技能运维：{' | '.join(skill_admin)}")
            if self._is_owner(ctx.user_id):
                lines.append(f"- 主人私聊看板：{pfx}/看板（或 {pfx}/状态 看板）")
                lines.append(f"- 主人深层记忆：{pfx}/主人记忆 [看/记 [私密]/忘 <ID或词>/同步]")
                lines.append(f"- 活体记忆审批：{pfx}/记忆 待审|通过|拒绝")
            lines.append("（发送任意主指令或带错子命令可查看具体用法）")
            await self._reply(ctx, "\n".join(lines))
            return True

        skill_hints = self.skills.collect_help_hints(pfx)
        skill_part = f"{' | '.join(skill_hints)} | " if skill_hints else ""

        if ctx.is_private:
            lines = [
                f"喵~ 咱是{self.cfg.bot_name}！私聊里直接发消息就行（指令可写 {pfx}/xxx 或直接 /xxx）：",
                "1. 直接文字、发图片/表情包，或引用消息和咱聊",
                f"2. {skill_part}{pfx}/搜索 <问题> — 联网搜索 | {pfx}/投喂 <食物> — 投喂 | {pfx}/看视频 <BV/链接> | {pfx}/搜B站 <词>",
                f"3. {pfx}/总结 [数量/时间] — 总结私聊记录（如 {pfx}/总结、{pfx}/总结 今天）",
                f"4. {pfx}/梗 — 查看热梗词典 | {pfx}/更新日志",
            ]
        else:
            lines = [
                f"喵~ 咱是{self.cfg.bot_name}！群内指令请加前缀「{self.cfg.command_prefix}」（或 @咱）：",
                "1. 直接 @咱 或叫名字，就能陪你聊天、看图、接热梗、使用已装技能、自然语言点名互动",
                f"2. {skill_part}{pfx}/搜索 <问题> — 联网搜索 | {pfx}/投喂 <食物> — 投喂 | {pfx}/看视频 <BV/链接> | {pfx}/搜B站 <词>",
                f"3. {pfx}/总结 [数量/时间] — 总结群聊内容（如 {pfx}/总结、{pfx}/总结 100、{pfx}/总结 今天）",
                f"4. {pfx}/梗 — 查看热梗词典 | {pfx}/更新日志",
            ]
        if is_admin:
            lines.append(f"（管理员发 {pfx}/帮助 管理 查看运维指令）")
        await self._reply(ctx, "\n".join(lines))
        return True

    async def _handle_changelog_query(self, ctx: CommandContext, cmd: str) -> bool:
        head, arg = self._split_cmd(cmd)
        if head != "/更新日志":
            return False

        limit = 5
        if arg.isdigit():
            limit = max(1, min(12, int(arg)))
        await self._reply(ctx, self.changelog.format_for_command(limit=limit))
        return True

    async def _handle_feed_command(self, ctx: CommandContext, cmd: str, pfx: str) -> bool:
        head, food_arg = self._split_cmd(cmd)
        if head not in {"/投喂", "/feed"}:
            return False

        if not self.cfg.enable_satiety or self._state_engine is None:
            await self._reply(ctx, "饱食度模块暂时关闭中呢喵~")
            return True

        now_ts = int(time.time())
        if not food_arg:
            st = self._state_engine.advance_time(now_ts, update_last_active=False)
            label = self._state_engine.get_satiety_label(st.satiety)
            await self._reply(
                ctx,
                f"用法：{pfx}/投喂 <食物>（例如：{pfx}/投喂 小鱼干）\n"
                f"当前饱食度状态：{label}（{st.satiety:.0f}/100）",
            )
            return True

        if self._feed_bot is not None:
            feed_res = self._feed_bot(food_arg, ctx.session_id)
            accepted = bool(feed_res.get("accepted"))
            food_name = str(feed_res.get("food_name") or food_arg)
            satiety_after = float(feed_res.get("satiety_after", 0.0))
            satiety_label = str(feed_res.get("satiety_label") or "")
            mood_delta = float(feed_res.get("mood_delta", 0.0))
            reaction = str(feed_res.get("reaction") or "").strip()
        else:
            entry = self.foods.resolve_food(food_arg)
            res = self._state_engine.feed(
                food_name=entry.name,
                satiety_delta=entry.satiety_delta,
                mood_delta=entry.mood_delta,
                session_id=ctx.session_id,
                now_ts=now_ts,
            )
            accepted = res.accepted
            food_name = entry.name
            satiety_after = res.satiety_after
            satiety_label = res.satiety_label
            mood_delta = entry.mood_delta
            reaction = entry.reaction

        if not accepted:
            await self._reply(
                ctx,
                f"呜呜真的吃不下了喵！肚子已经圆滚滚的了（{satiety_label}，{satiety_after:.0f}/100），"
                f"先把「{food_name}」收起来一会儿再吃吧~",
            )
            self._on_reply_increment()
            return True

        if reaction:
            body = f"收到「{food_name}」啦！{reaction}"
        elif mood_delta < 0:
            body = f"皱着眉头咬了一口「{food_name}」……唔、怪怪的味道！"
        else:
            body = f"啊呜一口吃掉「{food_name}」啦喵~ 好吃！"

        await self._reply(
            ctx,
            f"{body}（当前：{satiety_label} {satiety_after:.0f}/100）",
        )
        self._on_reply_increment()
        return True

    async def _handle_summary(self, ctx: CommandContext, cmd: str) -> bool:
        head, arg = self._split_cmd(cmd)
        if head not in {"/总结", "/summary"}:
            return False
        now = int(time.time())
        if arg in {"今天", "今日", "today"}:
            today_start = int(
                datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            )
            messages = self.memory.get_messages_since(ctx.session_id, today_start, limit=300)
            scope_label = "今日私聊" if ctx.is_private else "今日群聊"
        elif re.fullmatch(r"\d+\s*[hH小时]+", arg):
            hours = max(1, min(72, int(re.findall(r"\d+", arg)[0])))
            messages = self.memory.get_messages_since(ctx.session_id, now - hours * 3600, limit=300)
            scope_label = f"最近 {hours} 小时"
        elif arg.isdigit():
            count = max(10, min(300, int(arg)))
            messages = self.memory.get_recent_messages(ctx.session_id, limit=count)
            scope_label = f"最近 {len(messages)} 条消息"
        else:
            messages = self.memory.get_recent_messages(ctx.session_id, limit=80)
            scope_label = f"最近 {len(messages)} 条消息"

        messages = [m for m in messages if m.message_id != ctx.message_id]
        summary = await self.llm.summarize_chat(
            messages=messages,
            scope_label=scope_label,
            is_private=ctx.is_private,
            session_id=ctx.session_id,
        )
        if messages:
            self.memory.save_summary(
                session_id=ctx.session_id,
                start_time=messages[0].created_at,
                end_time=messages[-1].created_at,
                summary_text=summary,
                covered_start_id=messages[0].id,
                covered_end_id=messages[-1].id,
            )
        sent_id = await self._reply(ctx, summary)
        self.memory.save_message(
            session_id=ctx.session_id,
            message_id=sent_id,
            user_id=ctx.self_id,
            nickname=self.cfg.bot_name,
            role="assistant",
            content=summary,
        )
        return True
