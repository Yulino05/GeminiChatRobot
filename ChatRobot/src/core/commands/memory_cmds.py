"""档案、关系、热梗与主人深层记忆斜杠指令处理器。"""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from core.content_assets import extract_sticker_tag
from core.identifiers import make_dm_session_id_for_user
from core.owner_memory import (
    extract_mmdd_from_text,
    infer_owner_memory_category,
)

if TYPE_CHECKING:
    from core.commands.handler import CommandContext

# 仅限 OWNER_QQ 本人使用的主人全局深层记忆管理指令入口集合
_OWNER_MEMORY_CMDS: tuple[str, ...] = ("/主人记忆",)


class MemoryCommandsMixin:
    """封装 /档案（含快捷 /记住）、/梗、/搜索 与 /主人记忆 相关指令。"""

    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any: ...

    async def _save_profile_memo(self, ctx: CommandContext, arg: str, pfx: str) -> None:
        if not arg:
            usage = (
                f"用法：{pfx}/记住 备注内容"
                if ctx.is_private
                else f"用法：{pfx}/记住 @群友 备注内容（不 @ 默认记住你自己哦~）"
            )
            await self._reply(ctx, usage)
            return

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

    async def _handle_profile_commands(
        self, ctx: CommandContext, cmd: str, pfx: str, is_admin: bool
    ) -> bool:
        head, rest = self._split_cmd(cmd)

        # 顶层高频快捷方式：/记住 [@群友] <内容>
        if head == "/记住":
            if not is_admin:
                await self._reply(ctx, "呜喵，这个管理指令只有管理员才能用哦~")
                return True
            await self._save_profile_memo(ctx, rest, pfx)
            return True

        if head != "/档案":
            return False

        if not is_admin:
            await self._reply(ctx, "呜喵，这个管理指令只有管理员才能用哦~")
            return True

        parts = rest.split(maxsplit=1) if rest else []
        sub = parts[0] if parts else ""
        sub_arg = parts[1].strip() if len(parts) > 1 else ""

        if not sub or sub == "看":
            profiles = self.memory.get_session_profiles(ctx.session_id, limit=15)
            relations = (
                []
                if ctx.is_private
                else self.memory.get_session_relations(ctx.session_id, limit=15)
            )
            if not profiles and not relations:
                await self._reply(
                    ctx,
                    f"小本本里暂时还是空的呢~ 多聊聊天我会自动成长记住大家，也可以用 {pfx}/记住 或 {pfx}/档案 关系 手动教我哦！",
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

        if sub == "记":
            await self._save_profile_memo(ctx, sub_arg, pfx)
            return True

        if sub == "忘":
            target_uid = (
                ctx.at_user_ids[0] if (not ctx.is_private and ctx.at_user_ids) else ctx.user_id
            )
            removed = self.memory.delete_user_profile_memo(ctx.session_id, target_uid)
            msg = (
                f"已忘记 ({target_uid}) 的性格与备注档案啦~"
                if removed
                else f"小本本里本来就没有 ({target_uid}) 的档案呢~"
            )
            await self._reply(ctx, msg)
            return True

        if sub == "关系":
            if ctx.is_private:
                await self._reply(ctx, "成员关系指令仅在群聊中可用哦~")
                return True
            desc = re.sub(r"@\S+", "", sub_arg).strip()
            unique_ats = list(dict.fromkeys(ctx.at_user_ids))
            if len(unique_ats) == 1 and unique_ats[0] != ctx.user_id:
                user_a, user_b = ctx.user_id, unique_ats[0]
            elif len(unique_ats) >= 2:
                user_a, user_b = unique_ats[0], unique_ats[1]
            else:
                await self._reply(
                    ctx,
                    f"用法：{pfx}/档案 关系 @A @B 关系描述（只 @ 一个人则默认记录你和 TA 的关系哦~）",
                )
                return True
            if not desc:
                await self._reply(
                    ctx,
                    f"别忘了写关系描述呀~ 例如：{pfx}/档案 关系 @卡丘 @小明 开黑经常翻车的固定搭档",
                )
                return True

            self.memory.upsert_relation(ctx.session_id, user_a, user_b, desc)
            nicks = self.memory.get_known_nicknames(ctx.session_id, [user_a, user_b])
            na, nb = nicks.get(user_a, user_a), nicks.get(user_b, user_b)
            await self._reply(ctx, f"关系记下啦喵~ 「{na} ↔ {nb}」：{desc}")
            return True

        if sub == "忘关系":
            if ctx.is_private:
                await self._reply(ctx, "成员关系指令仅在群聊中可用哦~")
                return True
            unique_ats = list(dict.fromkeys(ctx.at_user_ids))
            if len(unique_ats) == 1 and unique_ats[0] != ctx.user_id:
                ua, ub = ctx.user_id, unique_ats[0]
            elif len(unique_ats) >= 2:
                ua, ub = unique_ats[0], unique_ats[1]
            else:
                await self._reply(ctx, f"用法：{pfx}/档案 忘关系 @A @B")
                return True
            removed = self.memory.delete_relation(ctx.session_id, ua, ub)
            await self._reply(
                ctx, "已清除这两位成员的关系记录啦~" if removed else "本来就没有记过这两位的关系呢~"
            )
            return True

        if sub == "提炼":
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
                    f"（发 {pfx}/档案 查看）。"
                )
            await self._reply(ctx, reply_msg)
            return True

        await self._reply(
            ctx,
            f"用法：{pfx}/档案 [看 | 记 [@群友] <内容> | 忘 [@群友] | 关系 @A @B <描述> | 忘关系 @A @B | 提炼]\n"
            f"（也可直接发 {pfx}/记住 [@群友] <内容>）",
        )
        return True

    async def _handle_meme_commands(
        self, ctx: CommandContext, cmd: str, pfx: str, is_admin: bool
    ) -> bool:
        head, rest = self._split_cmd(cmd)

        if head == "/梗":
            parts = rest.split(maxsplit=1) if rest else []
            sub = parts[0] if parts else ""
            sub_arg = parts[1].strip() if len(parts) > 1 else ""

            if not sub or sub == "看":
                global_rules = self.memes.load_global_rules()
                session_rules = self.memory.get_session_memes(ctx.session_id, limit=30)
                if not global_rules and not session_rules:
                    await self._reply(
                        ctx,
                        f"词典还是空的呢~ 可以用 {pfx}/梗 学 教我新梗，或者编辑 prompts/lexicon/memes.txt！",
                    )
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

            if sub == "学":
                if not is_admin:
                    await self._reply(ctx, "呜喵，这个管理指令只有管理员才能用哦~")
                    return True
                kw_parts = sub_arg.split(maxsplit=1)
                if len(kw_parts) < 2:
                    await self._reply(
                        ctx,
                        f"用法：{pfx}/梗 学 <关键词> <含义> [触发]\n示例：{pfx}/梗 学 及其及其 指的是Gemini谐音梗 触发",
                    )
                    return True
                keyword, meaning = kw_parts[0].strip(), kw_parts[1].strip()
                auto_trigger = False
                for suffix in (" 自动触发", " 触发"):
                    if meaning.endswith(suffix):
                        auto_trigger = True
                        meaning = meaning[: -len(suffix)].strip()
                        break
                if not keyword or not meaning:
                    await self._reply(
                        ctx,
                        f"关键词和含义都要填哦~ 示例：{pfx}/梗 学 及其及其 指的是Gemini谐音梗 触发",
                    )
                    return True
                self.memory.upsert_meme(ctx.session_id, keyword, meaning, auto_trigger=auto_trigger)
                mode_tag = "（命中自动跳出来接话）" if auto_trigger else "（静默理解）"
                await self._reply(ctx, f"学会新梗啦喵~ 「{keyword}」：{meaning} {mode_tag}")
                return True

            if sub == "忘":
                if not is_admin:
                    await self._reply(ctx, "呜喵，这个管理指令只有管理员才能用哦~")
                    return True
                if not sub_arg:
                    await self._reply(ctx, f"用法：{pfx}/梗 忘 <关键词>")
                    return True
                removed = self.memory.delete_meme(ctx.session_id, sub_arg)
                await self._reply(
                    ctx,
                    f"已忘记本会话的热梗「{sub_arg}」啦~"
                    if removed
                    else f"本会话词典里没找到「{sub_arg}」呢（全局词典请直接编辑 prompts/lexicon/memes.txt）~",
                )
                return True

            usage = (
                f"用法：{pfx}/梗 [看 | 学 <关键词> <含义> [触发] | 忘 <关键词>]"
                if is_admin
                else f"用法：{pfx}/梗（查看本会话与全局热梗词典）"
            )
            await self._reply(ctx, usage)
            return True

        if head == "/搜索":
            if not rest:
                await self._reply(
                    ctx, f"用法：{pfx}/搜索 <问题或关键词>，例如：{pfx}/搜索 今天北京天气"
                )
                return True
            answer = await self.llm.search_online(
                query=rest,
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
        head, rest = self._split_cmd(cmd)
        if head not in _OWNER_MEMORY_CMDS:
            return False
        if not self._is_owner(ctx.user_id):
            await self._reply(ctx, "呜喵，主人深层记忆指令只有主人本人才可以用哦~")
            return True

        parts = rest.split(maxsplit=1) if rest else []
        sub = parts[0] if parts else ""
        sub_arg = parts[1].strip() if len(parts) > 1 else ""

        if not sub or sub == "看":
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
                        f"公开的跨群记忆还是空的呢~（另有 {hidden_private} 条[仅私聊]记忆已自动隐藏，私聊我发送 /主人记忆 可查看全部）",
                    )
                else:
                    await self._reply(
                        ctx,
                        f"主人深层记忆库还是空的呢~ 和我私聊日常会自动提炼，也可以用 {pfx}/主人记忆 记 <内容> 手动记下哦！",
                    )
                return True

            today_mmdd = datetime.now().strftime("%m-%d")
            now = int(time.time())
            lines = ["【主人深层记忆小本本】"]
            for m in visible:
                scope_label = "群共享" if m.share_in_group else "仅私聊"
                tags = [scope_label]
                if m.event_mmdd:
                    tags.append(
                        "★今日纪念日" if m.event_mmdd == today_mmdd else f"日期:{m.event_mmdd}"
                    )
                if m.expires_at is not None:
                    remain_days = max(1, (m.expires_at - now + 86399) // 86400)
                    tags.append(f"约剩{remain_days}天")
                lines.append(f"- #{m.id} [{m.category}] {m.content}（{' | '.join(tags)}）")
            if hidden_private > 0:
                lines.append(
                    f"（为保护隐私，另有 {hidden_private} 条[仅私聊]记忆已隐藏，请私聊我查看）"
                )
            await self._reply(ctx, "\n".join(lines))
            return True

        if sub == "记":
            raw_arg = sub_arg
            share_in_group = True
            for priv_tag in ("私密 ", "仅私聊 ", "[私密]", "（私密）", "(私密)"):
                if raw_arg.startswith(priv_tag):
                    share_in_group = False
                    raw_arg = raw_arg[len(priv_tag) :].strip()
                    break
            if not raw_arg:
                await self._reply(
                    ctx,
                    f"用法：{pfx}/主人记忆 记 [私密] <内容>\n"
                    f"示例：{pfx}/主人记忆 记 12月23日是我的生日\n"
                    f"示例：{pfx}/主人记忆 记 私密 最近工作有点累（加「私密」仅在私聊记住，绝不在群里提）",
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

        if sub == "忘":
            if not sub_arg:
                await self._reply(
                    ctx,
                    f"用法：{pfx}/主人记忆 忘 <编号ID 或 关键词>（先发 {pfx}/主人记忆 查看编号）",
                )
                return True
            owner_ids = list(self.cfg.owner_users) or [ctx.user_id]
            removed = self.memory.delete_owner_memory(owner_ids, sub_arg)
            await self._reply(
                ctx,
                f"已从主人深层记忆中抹掉 {removed} 条相关记录啦~"
                if removed > 0
                else f"主人深层记忆里没找到匹配「{sub_arg}」的条目呢~",
            )
            return True

        if sub == "同步":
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
                await self._reply(
                    ctx, f"刚翻看了 {scanned} 条私聊消息，里面暂时没有需要新增的长期重点记忆哦~"
                )
            else:
                await self._reply(
                    ctx,
                    f"同步完成啦主人喵~ 本次扫描 {scanned} 条私聊消息，新增/更新了 {saved} 条深层记忆"
                    f"（发 {pfx}/主人记忆 查看）。",
                )
            return True

        await self._reply(
            ctx,
            f"用法：{pfx}/主人记忆 [看 | 记 [私密] <内容> | 忘 <ID或关键词> | 同步]",
        )
        return True
