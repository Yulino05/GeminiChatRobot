"""管理员运维、状态面板与 QQ 白名单/友军动态管理斜杠指令处理器。"""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING, Any

from core.identifiers import (
    extract_platform,
    extract_raw_id,
    normalize_session_id,
    normalize_user_id,
)
from platform_constants import DEFAULT_IM_PLATFORM, QQ_PLATFORM_NAME

if TYPE_CHECKING:
    from core.commands.handler import CommandContext

logger = logging.getLogger("core.commands")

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
    "/B站待审",
    "/b站待审",
    "/B站通过",
    "/b站通过",
    "/B站拒绝",
    "/b站拒绝",
    "/加演练模式B站视频",
    "/加演练模式b站视频",
    "/删演练模式B站视频",
    "/删演练模式b站视频",
    "/加B站用户",
    "/加b站用户",
    "/删B站用户",
    "/删b站用户",
)


class AdminCommandsMixin:
    """封装 /状态、/详细状态、/猫薄荷、/静音、/恢复、/清空上下文、QQ 白名单与友军管理指令。"""

    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any: ...

    async def _handle_admin_commands(
        self, ctx: CommandContext, cmd: str, pfx: str, is_admin: bool
    ) -> bool:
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
            await self._reply(
                ctx, "已清除这两位成员的关系记录啦~" if removed else "本来就没有记过这两位的关系呢~"
            )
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
                        seg.strip() for seg in re.split(r"[;；\n]+", items_part) if seg.strip()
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
        plat = extract_platform(item, default=DEFAULT_IM_PLATFORM)
        raw = extract_raw_id(item)
        if plat == QQ_PLATFORM_NAME and raw.isdigit():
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

    async def _handle_whitelist_admin_commands(
        self, ctx: CommandContext, cmd: str, pfx: str
    ) -> bool:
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
                        await self._reply(
                            ctx, f"「{self._format_id_for_env(norm_target)}」已经在{label}里啦~"
                        )
                        return True
                    current.add(norm_target)
                    verb = "已加入"
                else:
                    if norm_target not in current:
                        await self._reply(
                            ctx, f"{label}里本来就没有「{self._format_id_for_env(norm_target)}」呢~"
                        )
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
            mood_line = f"- 当前情绪：{st.activity_mode}"
            if self.cfg.enable_satiety:
                satiety_line = f"- 当前饱食度：{self._state_engine.get_satiety_label(st.satiety)}"
            else:
                satiety_line = "- 当前饱食度：已关闭"
        else:
            mood_line = "- 当前情绪：未初始化"
            satiety_line = "- 当前饱食度：未初始化"

        lines = [
            f"【{self.cfg.bot_name} 运行状态】",
            f"- 当前版本：{self.changelog.get_current_version_label()}",
            f"- 模型：{self.cfg.gemini_model}（话量：{self.cfg.reply_verbosity}）",
            mood_line,
            satiety_line,
            f"- 本会话记录：{msg_count} 条",
            f"- 本次启动累计回复：{reply_count} 次",
            f"- 识图缓存：{cache_count} 张（本次启动命中 {cache_hit_count} 次）",
            self._format_interjection_line(ctx),
            f"（发送 {pfx}/详细状态 查看完整面板）",
        ]
        await self._reply(ctx, "\n".join(lines))

    async def _handle_detailed_status(self, ctx: CommandContext) -> None:
        total_stickers, daily_buckets, rule_buckets = self.stickers.count_stickers()
        sticker_bucket_desc = (
            f"{daily_buckets} 日常桶 + {rule_buckets} 规则桶"
            if rule_buckets > 0
            else f"{daily_buckets} 桶"
        )
        catchphrase_count = len(self.catchphrases.load_entries())
        meme_count = len(self.memes.load_global_rules()) + len(
            self.memory.get_session_memes(ctx.session_id)
        )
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
            (
                f"- 模型分级：主 {self.cfg.gemini_model}"
                f" / 后台 {self.cfg.bg_model}"
                f" / 反思 {self.cfg.reflection_model}"
            ),
            err_line,
            (
                f"- 主人深层记忆：{'开' if self.cfg.enable_owner_memory else '关'}"
                f"（有效 {owner_mem_count} 条 / 每 {self.cfg.owner_memory_sync_interval} 条私聊同步）"
            ),
            *self.skills.collect_status_lines(),
            f"- 表情包库存：{total_stickers} 张（{sticker_bucket_desc}，发图概率 {self.cfg.sticker_reply_probability:.0%}）",
            f"- 二次元口癖池：{catchphrase_count} 条（触发概率 {self.cfg.catchphrase_probability:.0%}）",
            f"- 热梗/黑话词典：{meme_count} 条",
            (
                f"- 拟人交互：分段连发({'开' if self.cfg.split_reply_bubbles else '关'}/最多{self.cfg.max_reply_bubbles}条)"
                f" | 自主[PASS]({'开' if self.cfg.allow_ambient_pass else '关'})"
                f" | +1复读({self.cfg.repeat_plus_one_probability:.0%})"
                f" | 上下文注意力({'开' if self.cfg.enable_context_attention else '关'})"
                f" | 关键词唤醒({'开' if self.cfg.enable_attention_activation else '关'}/阈值{self.cfg.attention_wake_threshold:.2f})"
                f" | 表达避重({'开' if self.cfg.enable_reply_anti_repeat else '关'}/近{self.cfg.reply_anti_repeat_window}条)"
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
            lines.append(
                f"- 当前情绪：{st.activity_mode}"
                f"（情绪 {st.mood:.0f} / 精力 {st.energy:.0f} / 社交电量 {st.social_battery:.0f}）"
            )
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
