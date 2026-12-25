"""群聊与私聊斜杠指令路由器（跨平台命名空间 ID + 可插拔技能分发）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import re
import time
from typing import Any, Awaitable, Callable

from actions import ActionRegistry
from core.changelog_tool import ChangelogManager
from core.config import Settings
from core.content_assets import (
    CatchphraseManager,
    FoodLexiconManager,
    MemeManager,
    StickerManager,
    extract_sticker_tag,
)
from core.identifiers import (
    SessionId,
    UserId,
    extract_platform,
    extract_raw_id,
    make_dm_session_id_for_user,
    normalize_session_id,
    normalize_user_id,
)
from core.llm import GeminiLLM
from core.memory import MemoryStore
from core.owner_memory import (
    OwnerMemoryService,
    extract_mmdd_from_text,
    infer_owner_memory_category,
)
from core.profile_growth import ProfileGrowthService
from core.pacing import DynamicInterjectionTracker, MessageDebouncer, extract_command_text
from skills import SkillCommandContext, SkillRegistry

logger = logging.getLogger(__name__)

# 仅限 OWNER_QQ 本人使用的主人全局深层记忆管理指令集合
_OWNER_MEMORY_CMDS: tuple[str, ...] = (
    "/记主人",
    "/看主人记忆",
    "/主人记忆",
    "/忘主人记忆",
    "/同步主人记忆",
)

# 仅限管理员（ADMIN_USERS 与 OWNER_QQ）使用的会话与运维指令集合
_ADMIN_CMDS: tuple[str, ...] = (
    "/静音",
    "/闭嘴",
    "/恢复",
    "/说话",
    "/清空上下文",
    "/清空记忆",
    "/忘记",
    "/忘关系",
    "/忘梗",
    "/学梗",
    "/记住",
    "/印象",
    "/关系",
    "/看档案",
    "/档案",
    "/看关系",
    "/提炼档案",
    "/成长",
    "/记更新",
    "/写更新",
    "/记录更新",
    "/状态",
    "/status",
    "/详细状态",
    "/status_detail",
    "/fullstatus",
    "/猫薄荷",
    "/恢复精力",
    "/回血",
    "/加友军",
    "/删友军",
    "/加群",
    "/删群",
    "/加私聊",
    "/删私聊",
    "/看白名单",
    "/B站状态",
    "/b站状态",
    "/B站演练模式",
    "/b站演练模式",
    "/B站只读",
    "/b站只读",
    "/B站恢复",
    "/b站恢复",
    "/B站刷一下",
    "/b站刷一下",
    "/加演练模式B站视频",
    "/加演练模式b站视频",
    "/删演练模式B站视频",
    "/删演练模式b站视频",
    "/加B站用户",
    "/加b站用户",
    "/删B站用户",
    "/删b站用户",
)


@dataclass
class CommandContext:
    session_id: SessionId
    target_id: str
    user_id: UserId
    self_id: UserId
    message_id: int | None
    nickname: str
    text: str
    at_user_ids: list[UserId]
    is_private: bool
    is_at_bot: bool = False
    is_public_channel: bool = False
    send_text: Callable[..., Awaitable[int | None]] | None = None

    def __post_init__(self) -> None:
        self.session_id = normalize_session_id(self.session_id, is_private=self.is_private)
        self.target_id = str(self.target_id)
        self.user_id = normalize_user_id(self.user_id)
        self.self_id = normalize_user_id(self.self_id)
        self.at_user_ids = [normalize_user_id(u) for u in self.at_user_ids]


class CommandHandler:
    def __init__(
        self,
        *,
        cfg: Settings,
        memory: MemoryStore,
        llm: GeminiLLM,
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
        send_text: Callable[..., Awaitable[int | None]],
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

    async def _reply(self, ctx: CommandContext, text: str) -> int | None:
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
        if await self._handle_profile_commands(ctx, cmd, is_admin):
            return True
        if await self._handle_meme_commands(ctx, cmd, pfx, is_admin):
            return True
        if await self._handle_owner_memory_commands(ctx, cmd, pfx):
            return True
        if await self._handle_admin_commands(ctx, cmd, pfx, is_admin):
            return True
        return False

    async def _handle_help(self, ctx: CommandContext, cmd: str, pfx: str, is_admin: bool) -> bool:
        if cmd not in {"/帮助", "/help", "/菜单"}:
            return False

        skill_hints = self.skills.collect_help_hints(pfx)
        skill_part = f"{' | '.join(skill_hints)} | " if skill_hints else ""

        if ctx.is_private:
            lines = [
                f"喵~ 咱是{self.cfg.bot_name}！私聊里直接发消息就行（指令可写 {pfx}/xxx 或直接 /xxx）：",
                "1. 直接文字、发图片/表情包，或引用消息和咱聊",
                f"2. {skill_part}{pfx}/搜索 <问题> — 联网搜索 | {pfx}/投喂 <食物> — 投喂 | {pfx}/看视频 <BV/链接> | {pfx}/搜B站 <词>",
                f"3. {pfx}/总结 [数量/时间] — 总结私聊记录（如 {pfx}/总结、{pfx}/总结 今天）",
                f"4. {pfx}/看梗 | {pfx}/更新日志",
            ]
        else:
            lines = [
                f"喵~ 咱是{self.cfg.bot_name}！群内指令请加前缀「{self.cfg.command_prefix}」（或 @咱）：",
                "1. 直接 @咱 或叫名字，就能陪你聊天、看图、接热梗、使用已装技能、自然语言点名互动",
                f"2. {skill_part}{pfx}/搜索 <问题> — 联网搜索 | {pfx}/投喂 <食物> — 投喂 | {pfx}/看视频 <BV/链接> | {pfx}/搜B站 <词>",
                f"3. {pfx}/总结 [数量/时间] — 总结群聊内容（如 {pfx}/总结、{pfx}/总结 100、{pfx}/总结 今天）",
                f"4. {pfx}/看梗 | {pfx}/更新日志",
            ]
        if is_admin:
            admin_cmds = [
                f"{pfx}/静音",
                f"{pfx}/恢复",
                f"{pfx}/状态",
                f"{pfx}/详细状态",
                f"{pfx}/猫薄荷",
                f"{pfx}/清空上下文",
                f"{pfx}/学梗",
                f"{pfx}/记住",
                f"{pfx}/关系",
                f"{pfx}/看档案",
                f"{pfx}/忘记",
                f"{pfx}/忘关系",
                f"{pfx}/忘梗",
                f"{pfx}/提炼档案",
                f"{pfx}/加群",
                f"{pfx}/删群",
                f"{pfx}/加私聊",
                f"{pfx}/删私聊",
                f"{pfx}/加友军",
                f"{pfx}/删友军",
                f"{pfx}/看白名单",
                f"{pfx}/B站状态",
                f"{pfx}/B站演练模式",
                f"{pfx}/B站只读",
                f"{pfx}/B站恢复",
                f"{pfx}/B站刷一下",
                f"{pfx}/加演练模式B站视频",
                f"{pfx}/删演练模式B站视频",
                f"{pfx}/加B站用户",
                f"{pfx}/删B站用户",
                *self.skills.collect_admin_commands(pfx),
                f"{pfx}/记更新",
            ]
            lines.append(f"【管理员指令】{'、'.join(admin_cmds)}")
        if self._is_owner(ctx.user_id):
            lines.append(
                f"【主人深层记忆】{pfx}/记主人 [私密] <内容>、{pfx}/看主人记忆、{pfx}/忘主人记忆 <ID/词>、{pfx}/同步主人记忆"
            )
        await self._reply(ctx, "\n".join(lines))
        return True

    async def _handle_changelog_query(self, ctx: CommandContext, cmd: str) -> bool:
        matched_prefix = ""
        for prefix in ("/更新日志", "/更新", "/版本", "/changelog"):
            if cmd == prefix or cmd.startswith(prefix + " "):
                matched_prefix = prefix
                break
        if not matched_prefix:
            return False

        arg = cmd[len(matched_prefix) :].strip()
        limit = 5
        if arg.isdigit():
            limit = max(1, min(12, int(arg)))
        await self._reply(ctx, self.changelog.format_for_command(limit=limit))
        return True

    async def _handle_feed_command(self, ctx: CommandContext, cmd: str, pfx: str) -> bool:
        matched_prefix = ""
        for prefix in ("/投喂", "/喂食", "/feed"):
            if cmd == prefix or cmd.startswith(prefix + " "):
                matched_prefix = prefix
                break
        if not matched_prefix:
            return False

        if not self.cfg.enable_satiety or self._state_engine is None:
            await self._reply(ctx, "饱食度模块暂时关闭中呢喵~")
            return True

        food_arg = cmd[len(matched_prefix) :].strip()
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
        if not (cmd.startswith("/总结") or cmd.startswith("/summary")):
            return False
        arg = cmd.split(maxsplit=1)[1].strip() if " " in cmd else ""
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

    async def _handle_bili_user_commands(self, ctx: CommandContext, cmd: str, pfx: str) -> bool:
        """QQ 侧普通用户 B 站指令（/看视频、/搜B站），绝不在 B 站公开评论区暴露。"""
        if ctx.is_public_channel:
            return False

        if cmd == "/看视频" or cmd.startswith("/看视频 "):
            arg = cmd[len("/看视频") :].strip()
            if not arg:
                await self._reply(ctx, f"用法：{pfx}/看视频 <BV号或B站视频链接>")
                return True
            skill = self.skills.get_skill("video_watcher")
            if skill is None:
                await self._reply(ctx, "视频阅读技能尚未启用呢喵~")
                return True
            try:
                bvids = await skill.resolve_bvids(arg)
                if not bvids:
                    await self._reply(ctx, "没从消息里识别到有效的 B 站 BV 号或短链呢~")
                    return True
                report = await skill.analyze_video(bvid=bvids[0], record_timeline=True)
                hooks_part = f"\n看点：{'；'.join(report.hooks)}" if report.hooks else ""
                await self._reply(
                    ctx,
                    f"【{report.title}】UP主：{report.author}\n"
                    f"{report.summary}{hooks_part}\n"
                    f"{report.source_url}",
                )
                self._on_reply_increment()
            except Exception as exc:
                logger.warning("/看视频 执行失败 (%s): %s", arg[:60], exc)
                await self._reply(ctx, "呜喵，读取这个视频时出了点小状况，稍后再试试吧~")
            return True

        for search_pfx in ("/搜B站", "/搜b站"):
            if cmd == search_pfx or cmd.startswith(search_pfx + " "):
                query = cmd[len(search_pfx) :].strip()
                if not query:
                    await self._reply(ctx, f"用法：{pfx}/搜B站 <关键词>")
                    return True
                skill = self.skills.get_skill("video_watcher")
                if skill is None:
                    await self._reply(ctx, "视频搜索功能尚未启用呢喵~")
                    return True
                try:
                    results = await skill.search_videos(query, limit=5)
                except Exception as exc:
                    logger.warning("/搜B站 执行失败 (%s): %s", query[:40], exc)
                    await self._reply(ctx, "呜喵，搜索 B 站视频失败了，稍后再试试吧~")
                    return True
                if not results:
                    await self._reply(ctx, f"没搜到和「{query}」相关的 B 站视频呢~")
                    return True
                out_lines = [f"【B 站搜索：{query}】"]
                for idx, item in enumerate(results[:5], start=1):
                    out_lines.append(f"{idx}. 《{item.title}》({item.author})\n   {item.source_url}")
                await self._reply(ctx, "\n".join(out_lines))
                self._on_reply_increment()
                return True

        return False

    async def _handle_profile_commands(self, ctx: CommandContext, cmd: str, is_admin: bool) -> bool:
        if cmd.startswith("/记住") or cmd.startswith("/印象"):
            if not is_admin:
                await self._reply(ctx, "呜喵，这个管理指令只有管理员才能用哦~")
                return True
            arg = cmd.split(maxsplit=1)[1].strip() if " " in cmd else ""
            if not arg:
                usage = (
                    "用法：/记住 备注内容"
                    if ctx.is_private
                    else "用法：/记住 @群友 备注内容（不 @ 默认记住你自己哦~）"
                )
                await self._reply(ctx, usage)
                return True

            target_uid = ctx.at_user_ids[0] if (not ctx.is_private and ctx.at_user_ids) else ctx.user_id
            target_nick = ctx.nickname if target_uid == ctx.user_id else f"群友({target_uid})"
            if target_uid != ctx.user_id:
                existing = self.memory.get_user_profile(ctx.session_id, target_uid)
                if existing and existing.nickname:
                    target_nick = existing.nickname

            self.memory.upsert_user_profile(
                session_id=ctx.session_id,
                user_id=target_uid,
                nickname=target_nick,
                memo=arg,
            )
            await self._reply(ctx, f"记在小本本上啦喵~ 「{target_nick}」：{arg}")
            return True

        if not ctx.is_private and (cmd == "/关系" or cmd.startswith("/关系 ")):
            if not is_admin:
                await self._reply(ctx, "呜喵，这个管理指令只有管理员才能用哦~")
                return True
            desc = re.sub(r"@\S+", "", cmd[len("/关系") :]).strip()
            unique_ats = list(dict.fromkeys(ctx.at_user_ids))
            if len(unique_ats) == 1 and unique_ats[0] != ctx.user_id:
                user_a, user_b = ctx.user_id, unique_ats[0]
            elif len(unique_ats) >= 2:
                user_a, user_b = unique_ats[0], unique_ats[1]
            else:
                await self._reply(ctx, "用法：/关系 @A @B 关系描述（只 @ 一个人则默认记录你和 TA 的关系哦~）")
                return True
            if not desc:
                await self._reply(ctx, "别忘了写关系描述呀~ 例如：/关系 @卡丘 @小明 开黑经常翻车的固定搭档")
                return True

            self.memory.upsert_relation(ctx.session_id, user_a, user_b, desc)
            nicks = self.memory.get_known_nicknames(ctx.session_id, [user_a, user_b])
            na, nb = nicks.get(user_a, user_a), nicks.get(user_b, user_b)
            await self._reply(ctx, f"关系记下啦喵~ 「{na} ↔ {nb}」：{desc}")
            return True

        if cmd in {"/看档案", "/档案", "/看关系"}:
            if not is_admin:
                await self._reply(ctx, "呜喵，这个管理指令只有管理员才能用哦~")
                return True
            profiles = self.memory.get_session_profiles(ctx.session_id, limit=15)
            relations = [] if ctx.is_private else self.memory.get_session_relations(ctx.session_id, limit=15)
            if not profiles and not relations:
                await self._reply(
                    ctx,
                    "小本本里暂时还是空的呢~ 多聊聊天我会自动成长记住大家，也可以用 /记住 或 /关系 手动教我哦！",
                )
                return True
            sections: list[str] = ["【本会话小本本档案】"]
            if profiles:
                sections.append("▼ 性格与备注：")
                for p in profiles:
                    bits = []
                    if p.traits:
                        bits.append(f"性格：{p.traits}")
                    if p.memo:
                        bits.append(f"备注：{p.memo}")
                    sections.append(f"- {p.nickname}(ID:{p.user_id})：{' | '.join(bits)}")
            if relations:
                sections.append("▼ 成员关系：")
                for r in relations:
                    sections.append(f"- {r.nick_a} ↔ {r.nick_b}：{r.relation}")
            await self._reply(ctx, "\n".join(sections))
            return True

        return False

    async def _handle_meme_commands(self, ctx: CommandContext, cmd: str, pfx: str, is_admin: bool) -> bool:
        if cmd == "/学梗" or cmd.startswith("/学梗 "):
            if not is_admin:
                await self._reply(ctx, "呜喵，这个管理指令只有管理员才能用哦~")
                return True
            rest = cmd[len("/学梗") :].strip()
            parts = rest.split(maxsplit=1)
            if len(parts) < 2:
                await self._reply(
                    ctx,
                    f"用法：{pfx}/学梗 <关键词> <含义> [触发]\n示例：{pfx}/学梗 及其及其 指的是Gemini谐音梗 触发",
                )
                return True
            keyword, meaning = parts[0].strip(), parts[1].strip()
            auto_trigger = False
            for suffix in (" 自动触发", " 触发"):
                if meaning.endswith(suffix):
                    auto_trigger = True
                    meaning = meaning[: -len(suffix)].strip()
                    break
            if not keyword or not meaning:
                await self._reply(ctx, f"关键词和含义都要填哦~ 示例：{pfx}/学梗 及其及其 指的是Gemini谐音梗 触发")
                return True
            self.memory.upsert_meme(ctx.session_id, keyword, meaning, auto_trigger=auto_trigger)
            mode_tag = "（命中自动跳出来接话）" if auto_trigger else "（静默理解）"
            await self._reply(ctx, f"学会新梗啦喵~ 「{keyword}」：{meaning} {mode_tag}")
            return True

        if cmd in {"/看梗", "/热梗", "/词典"}:
            global_rules = self.memes.load_global_rules()
            session_rules = self.memory.get_session_memes(ctx.session_id, limit=30)
            if not global_rules and not session_rules:
                await self._reply(ctx, f"词典还是空的呢~ 可以用 {pfx}/学梗 教我新梗，或者编辑 prompts/lexicon/memes.txt！")
                return True
            lines_out = ["【热梗与黑话词典】"]
            if session_rules:
                lines_out.append("▼ 本会话专属梗：")
                for sm in session_rules[:15]:
                    flag = "[自动触发]" if sm.auto_trigger else "[静默]"
                    lines_out.append(f"- {sm.keyword} {flag}：{sm.meaning}")
            if global_rules:
                lines_out.append("▼ 全局词典 (prompts/lexicon/memes.txt)：")
                for gr in global_rules[:15]:
                    flag = "[自动触发]" if gr.auto_trigger else "[静默]"
                    lines_out.append(f"- {'/'.join(gr.keywords)} {flag}：{gr.meaning}")
            await self._reply(ctx, "\n".join(lines_out))
            return True

        for web_prefix in ("/搜索", "/联网搜索", "/搜", "/联网查", "/查梗"):
            if cmd == web_prefix or cmd.startswith(web_prefix + " "):
                query = cmd[len(web_prefix) :].strip()
                if not query:
                    await self._reply(ctx, f"用法：{pfx}/搜索 <问题或关键词>，例如：{pfx}/搜索 今天北京天气")
                    return True
                answer = await self.llm.search_online(
                    query=query,
                    speaker_card=self._build_single_speaker_card(ctx, is_admin),
                    is_private=ctx.is_private,
                    session_id=ctx.session_id,
                )
                clean_answer, _ = extract_sticker_tag(answer, [], sticker_manager=self.stickers)
                await self._reply(ctx, clean_answer or answer)
                self._on_reply_increment()
                return True

        return False

    async def _handle_owner_memory_commands(self, ctx: CommandContext, cmd: str, pfx: str) -> bool:
        if not any(cmd == c or cmd.startswith(c + " ") for c in _OWNER_MEMORY_CMDS):
            return False
        if not self._is_owner(ctx.user_id):
            await self._reply(ctx, "呜喵，主人深层记忆指令只有主人本人才可以用哦~")
            return True

        if cmd == "/记主人" or cmd.startswith("/记主人 "):
            raw_arg = cmd[len("/记主人") :].strip()
            share_in_group = True
            for priv_tag in ("私密 ", "仅私聊 ", "[私密]", "（私密）", "(私密)"):
                if raw_arg.startswith(priv_tag):
                    share_in_group = False
                    raw_arg = raw_arg[len(priv_tag) :].strip()
                    break
            if not raw_arg:
                await self._reply(
                    ctx,
                    f"用法：{pfx}/记主人 [私密] <内容>\n"
                    f"示例：{pfx}/记主人 12月23日是我的生日\n"
                    f"示例：{pfx}/记主人 私密 最近工作有点累（加「私密」仅在私聊记住，绝不在群里提）",
                )
                return True

            event_mmdd = extract_mmdd_from_text(raw_arg)
            category = infer_owner_memory_category(raw_arg, event_mmdd=event_mmdd)
            mem_id = self.memory.upsert_owner_memory(
                owner_id=ctx.user_id,
                category=category,
                content=raw_arg,
                share_in_group=share_in_group,
                event_mmdd=event_mmdd,
            )
            scope_tag = "跨群共享" if share_in_group else "仅限私聊"
            date_tip = f" | 纪念日：{event_mmdd}" if event_mmdd else ""
            priv_tip = (
                "（提示：私密条目以后直接私聊我记更稳妥哦~）"
                if (not share_in_group and not ctx.is_private)
                else ""
            )
            await self._reply(
                ctx,
                f"牢记在心啦主人喵~ #{mem_id} [{category}]（{scope_tag}{date_tip}）：{raw_arg}{priv_tip}",
            )
            return True

        if cmd in {"/看主人记忆", "/主人记忆"}:
            owner_ids = list(self.cfg.owner_users) or [ctx.user_id]
            visible = self.memory.get_owner_memories(
                owner_ids,
                for_group=(not ctx.is_private),
                limit=25,
            )
            total_all = self.memory.count_owner_memories(owner_ids)
            hidden_private = max(0, total_all - len(visible)) if not ctx.is_private else 0
            if not visible:
                if hidden_private > 0:
                    await self._reply(
                        ctx,
                        f"公开的跨群记忆还是空的呢~（另有 {hidden_private} 条[仅私聊]记忆已自动隐藏，私聊我发送 /看主人记忆 可查看全部）",
                    )
                else:
                    await self._reply(
                        ctx,
                        f"主人深层记忆库还是空的呢~ 和我私聊日常会自动提炼，也可以用 {pfx}/记主人 <内容> 手动记下哦！",
                    )
                return True

            today_mmdd = datetime.now().strftime("%m-%d")
            now = int(time.time())
            lines = ["【主人深层记忆小本本】"]
            for m in visible:
                scope_label = "群共享" if m.share_in_group else "仅私聊"
                tags = [scope_label]
                if m.event_mmdd:
                    tags.append("★今日纪念日" if m.event_mmdd == today_mmdd else f"日期:{m.event_mmdd}")
                if m.expires_at is not None:
                    remain_days = max(1, (m.expires_at - now + 86399) // 86400)
                    tags.append(f"约剩{remain_days}天")
                lines.append(f"- #{m.id} [{m.category}] {m.content}（{' | '.join(tags)}）")
            if hidden_private > 0:
                lines.append(f"（为保护隐私，另有 {hidden_private} 条[仅私聊]记忆已隐藏，请私聊我查看）")
            await self._reply(ctx, "\n".join(lines))
            return True

        if cmd == "/忘主人记忆" or cmd.startswith("/忘主人记忆 "):
            query = cmd[len("/忘主人记忆") :].strip()
            if not query:
                await self._reply(ctx, f"用法：{pfx}/忘主人记忆 <编号ID 或 关键词>（先发 {pfx}/看主人记忆 查看编号）")
                return True
            owner_ids = list(self.cfg.owner_users) or [ctx.user_id]
            removed = self.memory.delete_owner_memory(owner_ids, query)
            await self._reply(
                ctx,
                f"已从主人深层记忆中抹掉 {removed} 条相关记录啦~"
                if removed > 0
                else f"主人深层记忆里没找到匹配「{query}」的条目呢~",
            )
            return True

        if cmd == "/同步主人记忆":
            await self._reply(ctx, "收到主人！正在翻看我们的私聊记录提炼最新深层记忆...")
            dm_session_id = make_dm_session_id_for_user(ctx.user_id)
            saved, scanned = await self.owner_memory.sync_from_private(
                dm_session_id,
                ctx.user_id,
                manual=True,
            )
            if scanned == 0:
                await self._reply(ctx, "我们还没有新的私聊记录可以提炼呢，先私聊和我唠两句吧~")
            elif saved == 0:
                await self._reply(ctx, f"刚翻看了 {scanned} 条私聊消息，里面暂时没有需要新增的长期重点记忆哦~")
            else:
                await self._reply(
                    ctx,
                    f"同步完成啦主人喵~ 本次扫描 {scanned} 条私聊消息，新增/更新了 {saved} 条深层记忆"
                    f"（发 {pfx}/看主人记忆 查看）。",
                )
            return True

        return False

    async def _handle_admin_commands(self, ctx: CommandContext, cmd: str, pfx: str, is_admin: bool) -> bool:
        if not any(cmd == c or cmd.startswith(c + " ") for c in _ADMIN_CMDS):
            return False
        if not is_admin:
            await self._reply(ctx, "呜喵，这个管理指令只有管理员才能用哦~")
            return True

        if cmd in {"/静音", "/闭嘴"}:
            self._muted_sessions.add(ctx.session_id)
            self.debouncer.clear_session(ctx.session_id)
            self.interjection.reset_group(ctx.session_id)
            self.actions.reset_session(ctx.session_id)
            await self._reply(ctx, f"好哒，我先乖乖闭麦潜水啦（管理员发 {pfx}/恢复 就能叫醒我）~")
            logger.info("管理员 %s 已静音会话 %s", ctx.user_id, ctx.session_id)
            return True

        if cmd in {"/恢复", "/说话"}:
            self._muted_sessions.discard(ctx.session_id)
            await self._reply(ctx, "咻——我回来啦！随时待命喵~")
            logger.info("管理员 %s 已恢复会话 %s", ctx.user_id, ctx.session_id)
            return True

        if cmd in {"/清空上下文", "/清空记忆"}:
            self.debouncer.clear_session(ctx.session_id)
            self.interjection.reset_group(ctx.session_id)
            self.actions.reset_session(ctx.session_id)
            if self._listening_window is not None:
                self._listening_window.reset_session(ctx.session_id)
            deleted = self.memory.clear_session_messages(ctx.session_id)
            await self._reply(
                ctx,
                f"已清空当前会话的 {deleted} 条历史记录，我们可以重新开聊啦（长期印象和表情包缓存已保留）~",
            )
            logger.info("管理员 %s 清空会话 %s 共 %d 条消息", ctx.user_id, ctx.session_id, deleted)
            return True

        if cmd.startswith("/忘记"):
            target_uid = ctx.at_user_ids[0] if (not ctx.is_private and ctx.at_user_ids) else ctx.user_id
            removed = self.memory.delete_user_profile_memo(ctx.session_id, target_uid)
            msg = (
                f"已忘记 ({target_uid}) 的性格与备注档案啦~"
                if removed
                else f"小本本里本来就没有 ({target_uid}) 的档案呢~"
            )
            await self._reply(ctx, msg)
            return True

        if not ctx.is_private and (cmd == "/忘关系" or cmd.startswith("/忘关系 ")):
            unique_ats = list(dict.fromkeys(ctx.at_user_ids))
            if len(unique_ats) == 1 and unique_ats[0] != ctx.user_id:
                ua, ub = ctx.user_id, unique_ats[0]
            elif len(unique_ats) >= 2:
                ua, ub = unique_ats[0], unique_ats[1]
            else:
                await self._reply(ctx, "用法：/忘关系 @A @B")
                return True
            removed = self.memory.delete_relation(ctx.session_id, ua, ub)
            await self._reply(ctx, "已清除这两位成员的关系记录啦~" if removed else "本来就没有记过这两位的关系呢~")
            return True

        if cmd == "/忘梗" or cmd.startswith("/忘梗 "):
            kw = cmd[len("/忘梗") :].strip()
            if not kw:
                await self._reply(ctx, f"用法：{pfx}/忘梗 <关键词>")
                return True
            removed = self.memory.delete_meme(ctx.session_id, kw)
            await self._reply(
                ctx,
                f"已忘记本会话的热梗「{kw}」啦~"
                if removed
                else f"本会话词典里没找到「{kw}」呢（全局词典请直接编辑 prompts/lexicon/memes.txt）~",
            )
            return True

        if cmd in {"/提炼档案", "/成长"}:
            await self._reply(ctx, "收到！正在翻看上次提炼后的新聊天记录整理大家的性格和关系...")
            p_cnt, r_cnt, scanned = await self.growth.grow_session(
                ctx.session_id,
                sample_limit=max(50, self.cfg.profile_growth_interval),
                manual=True,
            )
            if scanned < 3:
                reply_msg = f"距离上次提炼只有 {scanned} 条新发言，等大家再多聊几句再来提炼吧~"
            else:
                reply_msg = (
                    f"提炼完成啦喵~ 本次扫描 {scanned} 条新消息，更新了 {p_cnt} 位成员性格、{r_cnt} 条关系"
                    f"（发 {pfx}/看档案 查看）。"
                )
            await self._reply(ctx, reply_msg)
            return True

        for log_prefix in ("/记更新", "/写更新", "/记录更新"):
            if cmd == log_prefix or cmd.startswith(log_prefix + " "):
                raw_body = cmd[len(log_prefix) :].strip()
                if not raw_body:
                    await self._reply(
                        ctx,
                        f"用法：{pfx}/记更新 <更新主题> | <要点1> ; <要点2>\n"
                        f"示例：{pfx}/记更新 优化群聊节奏 | 缩短追问等待 ; 减少重复表情包",
                    )
                    return True
                normalized = raw_body.replace("｜", "|")
                if "|" in normalized:
                    title_part, items_part = normalized.split("|", 1)
                    title = title_part.strip()
                    items = [
                        seg.strip()
                        for seg in re.split(r"[;；\n]+", items_part)
                        if seg.strip()
                    ]
                else:
                    title = normalized.strip()
                    items = [title]
                entry = self.changelog.append_entry(title=title, items=items)
                await self._reply(
                    ctx,
                    f"新版本记录已写入小本本并热生效啦喵~ {entry.version} | {entry.date} | {entry.title}"
                    f"（共 {len(entry.items)} 条要点，随时可以问我更新了什么或发 {pfx}/更新日志 查看）",
                )
                return True

        if cmd in {"/状态", "/status"}:
            await self._handle_status(ctx, pfx)
            return True

        if cmd in {"/详细状态", "/status_detail", "/fullstatus"}:
            await self._handle_detailed_status(ctx)
            return True

        if cmd in {"/猫薄荷", "/恢复精力", "/回血"}:
            if self._state_engine is None:
                await self._reply(ctx, "当前未启用状态机，已经精神满满啦喵~")
                return True
            st = self._state_engine.boost_with_catnip()
            await self._reply(
                ctx,
                f"吸了一大口猫薄荷——呜喵！！瞬间满血复活啦✨ "
                f"（精力 {st.energy:.0f}/100 | 社交电量 {st.social_battery:.0f}/100 | 心情 {st.mood:.0f}/100 | 模式：{st.activity_mode}）",
            )
            return True

        if await self._handle_whitelist_admin_commands(ctx, cmd, pfx):
            return True

        if not ctx.is_public_channel and await self._handle_bili_admin_commands(ctx, cmd, pfx):
            return True

        return False

    @staticmethod
    def _format_id_for_env(item: str) -> str:
        """QQ 命名空间存为紧凑纯数字，其余平台保留完整命名空间。"""
        plat = extract_platform(item, default="qq")
        raw = extract_raw_id(item)
        if plat == "qq" and raw.isdigit():
            return raw
        return item

    @staticmethod
    def _extract_target_id_arg(arg: str, ctx: CommandContext, *, allow_at: bool = True) -> str:
        cleaned = re.sub(r"@\S+", "", arg or "").strip()
        if cleaned:
            return cleaned
        if allow_at:
            for uid in ctx.at_user_ids:
                if uid != ctx.self_id:
                    return extract_raw_id(uid)
        return ""

    def _sync_after_env_update(self) -> None:
        if self._on_config_reloaded is not None:
            self._on_config_reloaded()

    async def _handle_whitelist_admin_commands(self, ctx: CommandContext, cmd: str, pfx: str) -> bool:
        if cmd == "/看白名单":
            groups = sorted(self._format_id_for_env(g) for g in self.cfg.allowed_groups)
            privs = sorted(self._format_id_for_env(u) for u in self.cfg.allowed_private_users)
            peers = sorted(self._format_id_for_env(u) for u in self.cfg.bot_peer_users)
            bili_vids = sorted(self.cfg.bili_allowed_video_oids)
            bili_users = sorted(self.cfg.bili_allowed_user_mids)
            lines = [
                "【当前白名单与友军列表】",
                f"- QQ 群白名单 ({len(groups)})：{', '.join(groups) or '空'}",
                f"- QQ 私聊白名单 ({len(privs)})：{', '.join(privs) or '空'}",
                f"- 机器人友军 ({len(peers)})：{', '.join(peers) or '空'}",
                f"- B 站视频白名单 ({len(bili_vids)})：{', '.join(bili_vids) or '不限'}",
                f"- B 站用户白名单 ({len(bili_users)})：{', '.join(bili_users) or '不限'}",
            ]
            await self._reply(ctx, "\n".join(lines))
            return True

        env_ops: tuple[tuple[str, str, bool, bool, str], ...] = (
            ("/加友军", "BOT_PEER_USERS", True, True, "机器人友军"),
            ("/删友军", "BOT_PEER_USERS", False, True, "机器人友军"),
            ("/加群", "ALLOWED_GROUPS", True, False, "QQ 群白名单"),
            ("/删群", "ALLOWED_GROUPS", False, False, "QQ 群白名单"),
            ("/加私聊", "ALLOWED_PRIVATE_USERS", True, True, "QQ 私聊白名单"),
            ("/删私聊", "ALLOWED_PRIVATE_USERS", False, True, "QQ 私聊白名单"),
        )
        for prefix, env_key, is_add, is_user, label in env_ops:
            if cmd == prefix or cmd.startswith(prefix + " "):
                raw_arg = cmd[len(prefix) :].strip()
                target = self._extract_target_id_arg(raw_arg, ctx, allow_at=is_user)
                if not target or (":" not in target and not target.isdigit()):
                    usage = f"{pfx}{prefix} <QQ号/@人>" if is_user else f"{pfx}{prefix} <群号>"
                    await self._reply(ctx, f"用法：{usage}")
                    return True

                if env_key == "ALLOWED_GROUPS":
                    current = set(self.cfg.allowed_groups)
                    norm_target = normalize_session_id(target, is_private=False)
                elif env_key == "ALLOWED_PRIVATE_USERS":
                    current = set(self.cfg.allowed_private_users)
                    norm_target = normalize_user_id(target)
                else:
                    current = set(self.cfg.bot_peer_users)
                    norm_target = normalize_user_id(target)

                if is_add:
                    if norm_target in current:
                        await self._reply(ctx, f"「{self._format_id_for_env(norm_target)}」已经在{label}里啦~")
                        return True
                    current.add(norm_target)
                    verb = "已加入"
                else:
                    if norm_target not in current:
                        await self._reply(ctx, f"{label}里本来就没有「{self._format_id_for_env(norm_target)}」呢~")
                        return True
                    current.discard(norm_target)
                    verb = "已移出"

                serialized = ",".join(sorted(self._format_id_for_env(x) for x in current))
                self.cfg.update_env_key(env_key, serialized)
                self._sync_after_env_update()
                await self._reply(
                    ctx,
                    f"{verb}{label}：{self._format_id_for_env(norm_target)}（已热写入 .env 并立即生效喵~）",
                )
                return True

        return False

    async def _handle_bili_admin_commands(self, ctx: CommandContext, cmd: str, pfx: str) -> bool:
        low_cmd = cmd.lower()

        if low_cmd == "/b站状态":
            bili_adapter = self._get_adapter("bilibili") if self._get_adapter else None
            cred_status = "未登录/缺失"
            try:
                from adapters.common.credentials import JsonCredentialStore

                cred_raw = JsonCredentialStore(self.cfg.bili_credentials_path).load()
                if cred_raw and cred_raw.get("SESSDATA") and cred_raw.get("DedeUserID"):
                    cred_status = f"有效 (UID={cred_raw.get('DedeUserID')})"
            except Exception:
                cred_status = "读取异常"

            quota_line = "未挂载外设"
            cb_line = "未挂载外设"
            if bili_adapter is not None:
                rl = getattr(bili_adapter, "rate_limiter", None)
                if rl is not None and hasattr(rl, "quota_summary"):
                    q = rl.quota_summary()
                    quota_line = (
                        f"小时余 {q['remaining_hour']}/{q['max_hour']} | "
                        f"日余 {q['remaining_day']}/{q['max_day']}"
                    )
                cb = getattr(bili_adapter, "circuit_breaker", None)
                if cb is not None:
                    if cb.is_open():
                        cb_line = f"熔断只读中（剩余 {cb.remaining_seconds():.0f}s）"
                    else:
                        cb_line = "正常"

            lines = [
                "【B 站组件状态】",
                f"- 评论外设：{'开' if self.cfg.enable_bilibili_adapter else '关'}（模式：{self.cfg.bili_comment_mode} | 演练模式：{'开' if self.cfg.bili_dry_run else '关'}）",
                f"- 凭证状态：{cred_status}",
                f"- 发评余量：{quota_line}",
                f"- 写通道熔断：{cb_line}",
                f"- 自主只读刷B站：{'开' if self.cfg.enable_bili_auto_browse else '关'}（间隔 {self.cfg.bili_auto_browse_interval_hours:.1f}h）",
            ]
            await self._reply(ctx, "\n".join(lines))
            return True

        if low_cmd == "/b站演练模式" or low_cmd.startswith("/b站演练模式 "):
            arg = cmd[len("/B站演练模式") :].strip().lower()
            if arg in {"开", "on", "true", "1"}:
                self.cfg.update_env_key("BILI_DRY_RUN", "true")
                self._sync_after_env_update()
                await self._reply(ctx, "已开启 B 站演练模式（BILI_DRY_RUN=true，仅记日志不发评，已热生效）~")
                return True
            if arg in {"关", "off", "false", "0"}:
                self.cfg.update_env_key("BILI_DRY_RUN", "false")
                self._sync_after_env_update()
                await self._reply(ctx, "已关闭 B 站演练模式（BILI_DRY_RUN=false，实弹发评已热生效）~")
                return True
            await self._reply(
                ctx,
                f"用法：{pfx}/B站演练模式 <开|关>（当前：{'开' if self.cfg.bili_dry_run else '关'}）",
            )
            return True

        if low_cmd == "/b站只读":
            bili_adapter = self._get_adapter("bilibili") if self._get_adapter else None
            if bili_adapter is None or getattr(bili_adapter, "circuit_breaker", None) is None:
                await self._reply(ctx, "当前未挂载 B 站评论外设呢~")
                return True
            bili_adapter.circuit_breaker.trip("admin_manual_readonly")
            await self._reply(ctx, "已手动熔断 B 站写通道，切换为只读模式（发 /B站恢复 可解除）~")
            return True

        if low_cmd == "/b站恢复":
            bili_adapter = self._get_adapter("bilibili") if self._get_adapter else None
            if bili_adapter is None or getattr(bili_adapter, "circuit_breaker", None) is None:
                await self._reply(ctx, "当前未挂载 B 站评论外设呢~")
                return True
            bili_adapter.circuit_breaker.reset()
            await self._reply(ctx, "已手动解除 B 站写通道熔断，恢复正常状态喵~")
            return True

        if low_cmd == "/b站刷一下":
            if self._trigger_bili_browse is None:
                await self._reply(ctx, "自主刷 B 站回调尚未挂载呢~")
                return True
            try:
                report = await self._trigger_bili_browse()
            except Exception as exc:
                logger.warning("/B站刷一下 异常: %s", exc)
                await self._reply(ctx, "呜喵，刚去刷 B 站时出了点小状况，稍后再试试吧~")
                return True
            if report is None:
                await self._reply(ctx, "本轮没刷到新的高分兴趣未看视频呢（确认有兴趣词或稍后再试）~")
                return True
            share_text = f"咱刚按兴趣刷到个有意思的视频《{report.title}》，主公有空可以瞄一眼~\n{report.source_url}"
            if ctx.is_private and self._is_owner(ctx.user_id):
                await self._reply(ctx, share_text)
            else:
                sent_dm = (
                    await self._notify_owners_text(share_text)
                    if self._notify_owners_text is not None
                    else False
                )
                if sent_dm:
                    await self._reply(ctx, f"刚刷到《{report.title}》，已经把视频直链悄悄私聊发给主公啦~")
                else:
                    await self._reply(ctx, f"刚刷到《{report.title}》并已写入小本本（当前未连 QQ 私聊通道，无法自动推送）~")
            return True

        bili_wl_ops: tuple[tuple[str, str, bool, str], ...] = (
            ("/加演练模式b站视频", "BILI_ALLOWED_VIDEO_OIDS", True, "B 站视频白名单"),
            ("/删演练模式b站视频", "BILI_ALLOWED_VIDEO_OIDS", False, "B 站视频白名单"),
            ("/加b站用户", "BILI_ALLOWED_USER_MIDS", True, "B 站用户白名单"),
            ("/删b站用户", "BILI_ALLOWED_USER_MIDS", False, "B 站用户白名单"),
        )
        for prefix_low, env_key, is_add, label in bili_wl_ops:
            if low_cmd == prefix_low or low_cmd.startswith(prefix_low + " "):
                arg = cmd[len(prefix_low) :].strip()
                if not arg:
                    hint = "<BV号或oid>" if "视频" in label else "<mid>"
                    await self._reply(ctx, f"用法：{pfx}{cmd.split()[0]} {hint}")
                    return True
                current = set(
                    self.cfg.bili_allowed_video_oids
                    if env_key == "BILI_ALLOWED_VIDEO_OIDS"
                    else self.cfg.bili_allowed_user_mids
                )
                if is_add:
                    if arg in current:
                        await self._reply(ctx, f"「{arg}」已经在{label}里啦~")
                        return True
                    current.add(arg)
                    verb = "已加入"
                else:
                    if arg not in current:
                        await self._reply(ctx, f"{label}里本来就没有「{arg}」呢~")
                        return True
                    current.discard(arg)
                    verb = "已移出"
                self.cfg.update_env_key(env_key, ",".join(sorted(current)))
                self._sync_after_env_update()
                await self._reply(ctx, f"{verb}{label}：{arg}（已热写入 .env 并立即生效喵~）")
                return True

        return False

    def _format_interjection_line(self, ctx: CommandContext) -> str:
        if ctx.is_private:
            return "- 插话概率：私聊直复模式"
        base_p = self.cfg.get_reply_probability(ctx.session_id)
        cur_p, _, cur_mode = self.interjection.compute_effective_probability(
            group_id=ctx.session_id,
            base_probability=base_p,
            is_owner=False,
            idle_multiplier=self.cfg.idle_reply_multiplier,
            owner_multiplier=self.cfg.owner_reply_multiplier,
            streak_multiplier=self.cfg.streak_reply_multiplier,
            active_window=self.cfg.active_chat_window_seconds,
            max_ambient_streak=self.cfg.max_consecutive_ambient_replies,
        )
        return (
            f"- 插话概率：基础 {base_p:.0%} / 当前 {cur_p:.0%}（{cur_mode}）"
            f" / 冷却：{self.cfg.get_group_cooldown(ctx.session_id):.1f}s"
        )

    async def _handle_status(self, ctx: CommandContext, pfx: str = "") -> None:
        reply_count, cache_hit_count = self._get_runtime_stats()
        msg_count = self.memory.count_session_messages(ctx.session_id)
        cache_count = self.memory.count_image_cache()

        if self._state_engine is not None:
            st = self._state_engine.advance_time(int(time.time()), update_last_active=False)
            satiety_part = (
                f" · {self._state_engine.get_satiety_label(st.satiety)}"
                if self.cfg.enable_satiety
                else ""
            )
            mood_line = (
                f"- 当前情绪：{st.activity_mode}{satiety_part}"
                f"（情绪 {st.mood:.0f} / 精力 {st.energy:.0f} / 社交电量 {st.social_battery:.0f}）"
            )
        else:
            mood_line = "- 当前情绪：未初始化"

        lines = [
            f"【{self.cfg.bot_name} 运行状态】",
            f"- 当前版本：{self.changelog.get_current_version_label()}",
            f"- 模型：{self.cfg.gemini_model}（话量：{self.cfg.reply_verbosity}）",
            mood_line,
            f"- 本会话记录：{msg_count} 条",
            f"- 本次启动累计回复：{reply_count} 次",
            f"- 识图缓存：{cache_count} 张（本次启动命中 {cache_hit_count} 次）",
            self._format_interjection_line(ctx),
            f"（发送 {pfx}/详细状态 查看完整面板）",
        ]
        await self._reply(ctx, "\n".join(lines))

    async def _handle_detailed_status(self, ctx: CommandContext) -> None:
        sticker_count = len(self.stickers.list_available_categories())
        catchphrase_count = len(self.catchphrases.load_entries())
        meme_count = len(self.memes.load_global_rules()) + len(self.memory.get_session_memes(ctx.session_id))
        owner_mem_count = self.memory.count_owner_memories(list(self.cfg.owner_users))
        muted_text = "已静音" if ctx.session_id in self._muted_sessions else "正常对话中"
        err_reporter = self.llm.error_reporter
        err_notify_flag = "开" if self.cfg.llm_error_notify_owner else "关"
        err_line = (
            f"- LLM 异常监控：累计 {err_reporter.total_errors} 次"
            f"（主人私聊告警：{err_notify_flag} | 归档：logs/llm_errors.log）"
        )
        if err_reporter.last_event is not None:
            last_ev = err_reporter.last_event
            err_line += f" | 最近：{last_ev.timestamp} {last_ev.category}"

        lines = [
            f"【{self.cfg.bot_name} 详细运行状态】",
            f"- 当前会话：{ctx.session_id}（{muted_text}）",
            f"- MUAI 实例：{self._instance_id or 'default'}",
            err_line,
            (
                f"- 主人深层记忆：{'开' if self.cfg.enable_owner_memory else '关'}"
                f"（有效 {owner_mem_count} 条 / 每 {self.cfg.owner_memory_sync_interval} 条私聊同步）"
            ),
            *self.skills.collect_status_lines(),
            f"- 表情包库存：{sticker_count} 张（发图概率 {self.cfg.sticker_reply_probability:.0%}）",
            f"- 二次元口癖池：{catchphrase_count} 条（触发概率 {self.cfg.catchphrase_probability:.0%}）",
            f"- 热梗/黑话词典：{meme_count} 条",
            (
                f"- 拟人交互：分段连发({'开' if self.cfg.split_reply_bubbles else '关'}/最多{self.cfg.max_reply_bubbles}条)"
                f" | 自主[PASS]({'开' if self.cfg.allow_ambient_pass else '关'})"
                f" | +1复读({self.cfg.repeat_plus_one_probability:.0%})"
                f" | 上下文注意力({'开' if self.cfg.enable_context_attention else '关'})"
                f" | 关键词唤醒({'开' if self.cfg.enable_attention_activation else '关'}/阈值{self.cfg.attention_wake_threshold:.2f})"
            ),
            (
                f"- 互动工具：{', '.join(self.actions.list_tool_names())}"
                f"（AI 自然语言调用：{'开' if self.cfg.enable_ai_action_tools else '关'}）"
            ),
        ]
        if not ctx.is_private:
            if self.cfg.enable_windowed_listening and self._listening_window is not None:
                lines.append(
                    f"- 本群监听状态：{self._listening_window.get_status_text(ctx.session_id)}"
                )
            else:
                lines.append("- 本群监听状态：常驻监听（窗口门控已关闭）")
        if self._state_engine is not None:
            now_ts = int(time.time())
            st = self._state_engine.advance_time(now_ts, update_last_active=False)
            if self.cfg.enable_satiety:
                sat_label = self._state_engine.get_satiety_label(st.satiety)
                last_food_text = st.last_food or "暂无"
                last_fed_desc = self._format_elapsed_since(st.last_fed_at, now_ts)
                lines.append(
                    f"- 饱食度：{st.satiety:.1f}/100（{sat_label} | 上次投喂：{last_food_text} / {last_fed_desc}"
                    f" | 衰减：{self.cfg.satiety_decay_per_hour:.1f}/h）"
                )
            else:
                lines.append("- 饱食度：已关闭")
            # 群聊严格隐藏 owner_signal_note 等私密字段，仅主人私聊可见
            if ctx.is_private and self._is_owner(ctx.user_id) and st.owner_signal_note:
                lines.append(f"- 近期反思线索（仅私聊可见）：{st.owner_signal_note}")
        await self._reply(ctx, "\n".join(lines))

    @staticmethod
    def _format_elapsed_since(ts: int, now_ts: int) -> str:
        if ts <= 0:
            return "尚未投喂"
        elapsed = max(0, int(now_ts) - int(ts))
        if elapsed < 60:
            return "刚刚"
        if elapsed < 3600:
            return f"{elapsed // 60} 分钟前"
        if elapsed < 86400:
            return f"{elapsed / 3600:.1f} 小时前"
        return f"{elapsed // 86400} 天前"
