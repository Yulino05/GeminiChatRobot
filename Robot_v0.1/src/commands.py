"""群聊与私聊斜杠指令路由器（独立解耦模块，按功能分组维护）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import re
import time
from typing import Any, Awaitable, Callable

from actions import ActionRegistry
from config import Settings
from content_assets import CatchphraseManager, MemeManager, StickerManager, extract_sticker_tag
from knowledge import KnowledgeBase
from llm import GeminiLLM
from memory import MemoryStore
from profile_growth import ProfileGrowthService
from tools import DynamicInterjectionTracker, MessageDebouncer, extract_command_text

logger = logging.getLogger(__name__)

_ADMIN_CMDS = (
    "/静音",
    "/闭嘴",
    "/恢复",
    "/说话",
    "/清空上下文",
    "/清空记忆",
    "/忘记",
    "/忘关系",
    "/忘梗",
    "/提炼档案",
    "/成长",
    "/更新知识库",
    "/重载知识库",
    "/状态",
    "/status",
)


@dataclass
class CommandContext:
    session_id: int
    target_id: int
    user_id: int
    self_id: int
    message_id: int | None
    nickname: str
    text: str
    at_user_ids: list[int]
    is_private: bool
    is_at_bot: bool = False


class CommandHandler:
    def __init__(
        self,
        *,
        cfg: Settings,
        memory: MemoryStore,
        llm: GeminiLLM,
        kb: KnowledgeBase,
        stickers: StickerManager,
        catchphrases: CatchphraseManager,
        memes: MemeManager,
        interjection: DynamicInterjectionTracker,
        debouncer: MessageDebouncer[Any],
        actions: ActionRegistry,
        growth: ProfileGrowthService,
        muted_sessions: set[int],
        send_text: Callable[..., Awaitable[int | None]],
        get_runtime_stats: Callable[[], tuple[int, int]],
        on_reply_increment: Callable[[], None],
    ) -> None:
        self.cfg = cfg
        self.memory = memory
        self.llm = llm
        self.kb = kb
        self.stickers = stickers
        self.catchphrases = catchphrases
        self.memes = memes
        self.interjection = interjection
        self.debouncer = debouncer
        self.actions = actions
        self.growth = growth
        self._muted_sessions = muted_sessions
        self._send_text = send_text
        self._get_runtime_stats = get_runtime_stats
        self._on_reply_increment = on_reply_increment

    def _is_owner(self, user_id: int) -> bool:
        return user_id in self.cfg.owner_users

    def _is_admin(self, user_id: int) -> bool:
        return user_id in self.cfg.admin_users or user_id in self.cfg.owner_users

    def _build_single_speaker_card(self, ctx: CommandContext, is_admin: bool) -> str:
        profile = self.memory.get_user_profile(ctx.session_id, ctx.user_id)
        memo = profile.memo if (profile and profile.memo) else "暂无"
        role_label = (
            "主人"
            if self._is_owner(ctx.user_id)
            else ("管理员" if is_admin else ("好友" if ctx.is_private else "群友"))
        )
        return f"- 昵称：{ctx.nickname} | QQ：{ctx.user_id} | 身份：{role_label} | 备注：{memo}"

    async def _reply(self, ctx: CommandContext, text: str) -> int | None:
        return await self._send_text(
            target_id=ctx.target_id,
            text=text,
            is_private=ctx.is_private,
            reply_message_id=(None if ctx.is_private else ctx.message_id),
        )

    async def handle(self, ctx: CommandContext) -> bool:
        """尝试解析并处理斜杠指令；命中并处理返回 True。"""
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
        if await self._handle_kb_query(ctx, cmd, pfx, is_admin):
            return True
        if await self._handle_summary(ctx, cmd):
            return True
        if await self._handle_profile_commands(ctx, cmd):
            return True
        if await self._handle_meme_commands(ctx, cmd, pfx, is_admin):
            return True
        if await self._handle_admin_commands(ctx, cmd, pfx, is_admin):
            return True
        return False

    async def _handle_help(self, ctx: CommandContext, cmd: str, pfx: str, is_admin: bool) -> bool:
        if cmd not in {"/帮助", "/help", "/菜单"}:
            return False
        if ctx.is_private:
            lines = [
                f"喵~ 我是{self.cfg.bot_name}！私聊里直接发消息就行（指令可写 {pfx}/xxx 或直接 /xxx）：",
                "1. 直接文字、发图片/表情包，或引用消息和我聊",
                f"2. {pfx}/查攻略 <问题> — 检索星际公民攻略；{pfx}/查梗 <词> — 联网查热梗",
                f"3. {pfx}/总结 [数量/时间] — 总结私聊记录（如 {pfx}/总结、{pfx}/总结 今天）",
                f"4. {pfx}/学梗 <词> <意思> [触发] | {pfx}/看梗 | {pfx}/记住 备注 | {pfx}/看档案",
            ]
        else:
            lines = [
                f"喵~ 我是{self.cfg.bot_name}！群内指令请加前缀「{self.cfg.command_prefix}」（或 @我）：",
                "1. 直接 @我 或叫我名字，就能陪你聊天、看图、接热梗、问星际公民攻略、自然语言点名互动",
                f"2. {pfx}/查攻略 <问题> — 查星际公民攻略 | {pfx}/查梗 <词> — 联网查最新热梗",
                f"3. {pfx}/总结 [数量/时间] — 总结群聊内容（如 {pfx}/总结、{pfx}/总结 100、{pfx}/总结 今天）",
                f"4. {pfx}/学梗 <词> <意思> [触发] | {pfx}/看梗 | {pfx}/记住 [@群友] 备注 | {pfx}/关系 @A @B 关系 | {pfx}/看档案",
            ]
        if is_admin:
            lines.append(
                f"【管理员指令】{pfx}/静音、{pfx}/恢复、{pfx}/状态、{pfx}/清空上下文、{pfx}/忘记、{pfx}/忘关系、{pfx}/忘梗、{pfx}/提炼档案、{pfx}/更新知识库"
            )
        await self._reply(ctx, "\n".join(lines))
        return True

    async def _handle_kb_query(self, ctx: CommandContext, cmd: str, pfx: str, is_admin: bool) -> bool:
        matched_prefix = ""
        for kb_prefix in ("/查攻略", "/攻略", "/查资料", "/知识库"):
            if cmd == kb_prefix or cmd.startswith(kb_prefix + " "):
                matched_prefix = kb_prefix
                break
        if not matched_prefix:
            return False

        query = cmd[len(matched_prefix) :].strip()
        if not query:
            await self._reply(ctx, f"用法：{pfx}/查攻略 <星际公民问题>，例如：{pfx}/查攻略 秃鹫号打捞怎么卖货")
            return True

        _, total_chunks = self.kb.get_stats()
        if total_chunks == 0:
            await self._reply(
                ctx,
                f"知识库里还是空的呢~ 请管理员先把星际公民攻略放进 knowledge 文件夹再发 {pfx}/更新知识库 喵！",
            )
            return True

        hits = await self.kb.search(query, top_k=4, min_score=0.45)
        kb_text = self.kb.format_chunks_for_prompt(hits)
        if not kb_text:
            await self._reply(ctx, f"翻遍了星际公民攻略库也没找到「{query}」相关内容捏，可以换个关键词再问我~")
            return True

        answer = await self.llm.chat_reply(
            recent_messages=[],
            current_sender=f"{ctx.nickname}(QQ:{ctx.user_id})",
            current_content=query,
            speaker_cards=self._build_single_speaker_card(ctx, is_admin),
            knowledge_context=kb_text,
            is_knowledge_query=True,
            is_direct=True,
            is_private=ctx.is_private,
        )
        clean_answer, _ = extract_sticker_tag(answer, [], sticker_manager=self.stickers)
        final_text = clean_answer or answer
        sent_id = await self._reply(ctx, final_text)
        self._on_reply_increment()
        self.memory.save_message(
            group_id=ctx.session_id,
            message_id=sent_id,
            user_id=ctx.self_id,
            nickname=self.cfg.bot_name,
            role="assistant",
            content=final_text,
        )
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
        )
        if messages:
            self.memory.save_summary(
                group_id=ctx.session_id,
                start_time=messages[0].created_at,
                end_time=messages[-1].created_at,
                summary_text=summary,
            )
        sent_id = await self._reply(ctx, summary)
        self.memory.save_message(
            group_id=ctx.session_id,
            message_id=sent_id,
            user_id=ctx.self_id,
            nickname=self.cfg.bot_name,
            role="assistant",
            content=summary,
        )
        return True

    async def _handle_profile_commands(self, ctx: CommandContext, cmd: str) -> bool:
        if cmd.startswith("/记住") or cmd.startswith("/印象"):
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
                group_id=ctx.session_id,
                user_id=target_uid,
                nickname=target_nick,
                memo=arg,
            )
            await self._reply(ctx, f"记在小本本上啦喵~ 「{target_nick}」：{arg}")
            return True

        if not ctx.is_private and (cmd == "/关系" or cmd.startswith("/关系 ")):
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
            na, nb = nicks.get(user_a, str(user_a)), nicks.get(user_b, str(user_b))
            await self._reply(ctx, f"关系记下啦喵~ 「{na} ↔ {nb}」：{desc}")
            return True

        if cmd in {"/看档案", "/档案", "/看关系"}:
            profiles = self.memory.get_group_profiles(ctx.session_id, limit=15)
            relations = [] if ctx.is_private else self.memory.get_group_relations(ctx.session_id, limit=15)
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
                    sections.append(f"- {p.nickname}(QQ:{p.user_id})：{' | '.join(bits)}")
            if relations:
                sections.append("▼ 成员关系：")
                for r in relations:
                    sections.append(f"- {r.nick_a} ↔ {r.nick_b}：{r.relation}")
            await self._reply(ctx, "\n".join(sections))
            return True

        return False

    async def _handle_meme_commands(self, ctx: CommandContext, cmd: str, pfx: str, is_admin: bool) -> bool:
        if cmd == "/学梗" or cmd.startswith("/学梗 "):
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
                await self._reply(ctx, f"词典还是空的呢~ 可以用 {pfx}/学梗 教我新梗，或者编辑 prompts/memes.txt！")
                return True
            lines_out = ["【热梗与黑话词典】"]
            if session_rules:
                lines_out.append("▼ 本会话专属梗：")
                for sm in session_rules[:15]:
                    flag = "[自动触发]" if sm.auto_trigger else "[静默]"
                    lines_out.append(f"- {sm.keyword} {flag}：{sm.meaning}")
            if global_rules:
                lines_out.append("▼ 全局词典 (prompts/memes.txt)：")
                for gr in global_rules[:15]:
                    flag = "[自动触发]" if gr.auto_trigger else "[静默]"
                    lines_out.append(f"- {'/'.join(gr.keywords)} {flag}：{gr.meaning}")
            await self._reply(ctx, "\n".join(lines_out))
            return True

        for web_prefix in ("/查梗", "/搜", "/联网查"):
            if cmd == web_prefix or cmd.startswith(web_prefix + " "):
                query = cmd[len(web_prefix) :].strip()
                if not query:
                    await self._reply(ctx, f"用法：{pfx}/查梗 <网络热梗或热点>，例如：{pfx}/查梗 哈基米")
                    return True
                answer = await self.llm.lookup_meme_online(
                    query=query,
                    speaker_card=self._build_single_speaker_card(ctx, is_admin),
                    is_private=ctx.is_private,
                )
                clean_answer, _ = extract_sticker_tag(answer, [], sticker_manager=self.stickers)
                await self._reply(ctx, clean_answer or answer)
                self._on_reply_increment()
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
            logger.info("管理员 %d 已静音会话 %d", ctx.user_id, ctx.session_id)
            return True

        if cmd in {"/恢复", "/说话"}:
            self._muted_sessions.discard(ctx.session_id)
            await self._reply(ctx, "咻——我回来啦！随时待命喵~")
            logger.info("管理员 %d 已恢复会话 %d", ctx.user_id, ctx.session_id)
            return True

        if cmd in {"/清空上下文", "/清空记忆"}:
            self.debouncer.clear_session(ctx.session_id)
            self.interjection.reset_group(ctx.session_id)
            self.actions.reset_session(ctx.session_id)
            deleted = self.memory.clear_session_messages(ctx.session_id)
            await self._reply(
                ctx,
                f"已清空当前会话的 {deleted} 条历史记录，我们可以重新开聊啦（长期印象和表情包缓存已保留）~",
            )
            logger.info("管理员 %d 清空会话 %d 共 %d 条消息", ctx.user_id, ctx.session_id, deleted)
            return True

        if cmd.startswith("/忘记"):
            target_uid = ctx.at_user_ids[0] if (not ctx.is_private and ctx.at_user_ids) else ctx.user_id
            removed = self.memory.delete_user_profile_memo(ctx.session_id, target_uid)
            msg = (
                f"已忘记 QQ({target_uid}) 的性格与备注档案啦~"
                if removed
                else f"小本本里本来就没有 QQ({target_uid}) 的档案呢~"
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
                else f"本会话词典里没找到「{kw}」呢（全局词典请直接编辑 prompts/memes.txt）~",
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

        if cmd in {"/更新知识库", "/重载知识库"}:
            await self._reply(ctx, "收到！正在扫描 knowledge 目录并增量更新星际公民攻略索引...")
            stats = await self.kb.sync_index()
            await self._reply(
                ctx,
                f"攻略知识库同步完成啦喵~ "
                f"本次新增/更新 {stats.updated_files} 个文档，清理 {stats.removed_files} 个旧文档；"
                f"当前共 {stats.total_files} 个文档、{stats.total_chunks} 条知识片段。",
            )
            return True

        if cmd in {"/状态", "/status"}:
            await self._handle_status(ctx)
            return True

        return False

    async def _handle_status(self, ctx: CommandContext) -> None:
        reply_count, cache_hit_count = self._get_runtime_stats()
        msg_count = self.memory.count_session_messages(ctx.session_id)
        cache_count = self.memory.count_image_cache()
        sticker_count = len(self.stickers.list_available_categories())
        catchphrase_count = len(self.catchphrases.load_entries())
        meme_count = len(self.memes.load_global_rules()) + len(self.memory.get_session_memes(ctx.session_id))
        kb_files, kb_chunks = self.kb.get_stats()
        muted_text = "已静音" if ctx.session_id in self._muted_sessions else "正常对话中"
        lines = [
            f"【{self.cfg.bot_name} 运行状态】",
            f"- 当前状态：{muted_text}",
            f"- 模型：{self.cfg.gemini_model}（话量：{self.cfg.reply_verbosity}）",
            f"- 本会话已存记录：{msg_count} 条",
            f"- 星际公民攻略库：{kb_files} 个文档 / {kb_chunks} 条片段（自动检索：{'开' if self.cfg.kb_auto_search else '关'}）",
            f"- 表情包库存：{sticker_count} 张（发图概率 {self.cfg.sticker_reply_probability:.0%}）",
            f"- 二次元口癖池：{catchphrase_count} 条（触发概率 {self.cfg.catchphrase_probability:.0%}）",
            f"- 热梗/黑话词典：{meme_count} 条",
            f"- 识图缓存：{cache_count} 张（本次启动命中 {cache_hit_count} 次）",
            (
                f"- 拟人交互：分段连发({'开' if self.cfg.split_reply_bubbles else '关'}/最多{self.cfg.max_reply_bubbles}条)"
                f" | 自主[PASS]({'开' if self.cfg.allow_ambient_pass else '关'})"
                f" | +1复读({self.cfg.repeat_plus_one_probability:.0%})"
                f" | 上下文注意力({'开' if self.cfg.enable_context_attention else '关'})"
            ),
            (
                f"- 互动工具：{', '.join(self.actions.list_tool_names())}"
                f"（AI 自然语言调用：{'开' if self.cfg.enable_ai_action_tools else '关'}）"
            ),
            f"- 本次启动累计回复：{reply_count} 次",
        ]
        if not ctx.is_private:
            base_p = self.cfg.get_reply_probability(ctx.target_id)
            cur_p, _, cur_mode = self.interjection.compute_effective_probability(
                group_id=ctx.target_id,
                base_probability=base_p,
                is_owner=False,
                idle_multiplier=self.cfg.idle_reply_multiplier,
                owner_multiplier=self.cfg.owner_reply_multiplier,
                streak_multiplier=self.cfg.streak_reply_multiplier,
                active_window=self.cfg.active_chat_window_seconds,
                max_ambient_streak=self.cfg.max_consecutive_ambient_replies,
            )
            lines.append(
                f"- 本群插话：基础 {base_p:.0%} / 当前 {cur_p:.0%}（{cur_mode}） / 冷却：{self.cfg.get_group_cooldown(ctx.target_id):.1f}s"
            )
        await self._reply(ctx, "\n".join(lines))
