"""管理员运维、状态面板与 QQ 白名单/友军动态管理斜杠指令处理器。"""

from __future__ import annotations

import logging
import re
import sys
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from core.identifiers import (
    extract_platform,
    extract_raw_id,
    normalize_session_id,
    normalize_user_id,
)
from core.memory.runtime_state_store import make_risk_global_session_id
from core.persona.affect_flavors import AffectReadonlySummary
from platform_constants import BILI_PLATFORM_NAME, DEFAULT_IM_PLATFORM, QQ_PLATFORM_NAME

if TYPE_CHECKING:
    from core.commands.handler import CommandContext

logger = logging.getLogger("core.commands")

# 仅限管理员（ADMIN_USERS 与 OWNER_QQ）使用的顶层指令入口集合（统一小写匹配）
_ADMIN_CMDS: tuple[str, ...] = (
    "/静音",
    "/恢复",
    "/状态",
    "/status",
    "/看板",
    "/dashboard",
    "/猫薄荷",
    "/清空上下文",
    "/档案",
    "/记住",
    "/白名单",
    "/b站",
)

_DASHBOARD_NOTE_PREVIEW_CHARS: int = 56
_POLARITY_ZH: dict[str, str] = {
    "positive": "积极",
    "negative": "消极",
}
_TARGET_SCOPE_ZH: dict[str, str] = {
    "owner": "对主人",
    "external": "对外界",
}


def _format_duration_compact(seconds: int) -> str:
    remain = max(0, int(seconds))
    if remain == 0:
        return "即将消散"
    if remain < 60:
        return f"剩 {remain} 秒"
    if remain < 3600:
        mins = max(1, (remain + 59) // 60)
        return f"剩 {mins} 分钟"
    hours, rem = divmod(remain, 3600)
    mins = rem // 60
    if hours >= 24:
        days, rem_hours = divmod(hours, 24)
        return f"剩 {days} 天 {rem_hours} 小时" if rem_hours else f"剩 {days} 天"
    return f"剩 {hours} 小时 {mins} 分钟" if mins else f"剩 {hours} 小时"


def _format_note_ttl(expires_at: int | None, now_ts: int) -> str:
    if expires_at is None:
        return "无期限"
    remain = max(0, int(expires_at) - int(now_ts))
    if remain == 0:
        return "即将过期"
    return _format_duration_compact(remain)


def format_owner_dashboard(
    *,
    state_snapshot: Any | None,
    affect_summary: AffectReadonlySummary | None,
    prospective_notes: Sequence[Any] = (),
    needs_approval_count: int = 0,
    pending_candidates_count: int = 0,
    public_risk_state: Any | None = None,
    token_budget_summary: Mapping[str, Any] | None = None,
    adaptive_thinking_enabled: bool = True,
    base_thinking_level: str = "low",
    auto_web_search_summary: Mapping[str, Any] | None = None,
    now_ts: int | None = None,
    command_prefix: str = "",
) -> str:
    """纯函数渲染主人私聊 5 段文本看板（零 SQL、零敏感路径/凭证、零内部强度浮点）。"""
    ts = int(now_ts if now_ts is not None else time.time())
    pfx = f"{command_prefix.strip()} " if (command_prefix or "").strip() else ""
    lines: list[str] = []

    # 1. 【情绪基调】
    lines.append("【情绪基调】")
    if state_snapshot is not None:
        activity_mode = str(getattr(state_snapshot, "activity_mode", "未知") or "未知")
        mood = float(getattr(state_snapshot, "mood", 60.0))
        mood_slow = float(getattr(state_snapshot, "mood_slow", mood))
        mood_fast = float(getattr(state_snapshot, "mood_fast", 0.0))
        energy = float(getattr(state_snapshot, "energy", 0.0))
        social_battery = float(getattr(state_snapshot, "social_battery", 0.0))
        satiety = float(getattr(state_snapshot, "satiety", 0.0))
        owner_signal_note = str(getattr(state_snapshot, "owner_signal_note", "") or "").strip()
        lines.append(
            f"- 活动模式：{activity_mode} | 心情：{mood:.0f}（慢 {mood_slow:.0f} / 快 {mood_fast:+.1f}）"
        )
        lines.append(
            f"- 精力：{energy:.0f}/100 | 社交电量：{social_battery:.0f}/100 | 饱食度：{satiety:.0f}/100"
        )
        if owner_signal_note:
            lines.append(f"- 主人反思线索：{owner_signal_note}")
    else:
        lines.append("- 状态机未初始化")

    # 2. 【活跃情绪味道（8 维）】
    lines.append("【活跃情绪味道（8 维）】")
    if affect_summary is None:
        lines.append("- 开关：未初始化 | 当前：平静 / 中立")
    elif not affect_summary.enabled:
        lines.append("- 开关：已关闭 | 当前：平静 / 中立")
    else:
        closure_text = (
            "已自然道别" if affect_summary.last_turn_closed_cleanly else "进行中 / 未道别"
        )
        lines.append(f"- 开关：开启 | 告别闭合：{closure_text}")
        if not affect_summary.active_items:
            lines.append("- 当前状态：平静 / 中立")
        else:
            for item in affect_summary.active_items:
                label_zh = str(item.get("label_zh") or item.get("flavor_id") or "情绪波动")
                polarity = _POLARITY_ZH.get(str(item.get("polarity") or ""), "中立")
                target_scope = _TARGET_SCOPE_ZH.get(
                    str(item.get("target_scope") or "owner"), "对主人"
                )
                stage = str(item.get("stage") or "active")
                rem_sec = int(item.get("remaining_seconds", 0) or 0)
                lines.append(
                    f"- {label_zh}（{polarity} / {target_scope} / 阶段:{stage} / {_format_duration_compact(rem_sec)}）"
                )

    # 3. 【待跟进小纸条】
    lines.append("【待跟进小纸条】")
    note_list = list(prospective_notes)
    lines.append(f"- 本会话活跃：{len(note_list)} 条")
    if note_list:
        for idx, note in enumerate(note_list[:3], start=1):
            raw_content = re.sub(r"\s+", " ", str(getattr(note, "content", "") or "").strip())
            preview = (
                raw_content
                if len(raw_content) <= _DASHBOARD_NOTE_PREVIEW_CHARS
                else raw_content[: _DASHBOARD_NOTE_PREVIEW_CHARS - 1] + "…"
            )
            ttl_desc = _format_note_ttl(getattr(note, "expires_at", None), ts)
            lines.append(f"  {idx}. {preview}（{ttl_desc}）")
    else:
        lines.append("- 暂无待跟进小纸条")

    # 4. 【记忆待审队列】
    lines.append("【记忆待审队列】")
    safe_approval = max(0, int(needs_approval_count))
    safe_pending = max(0, int(pending_candidates_count))
    lines.append(f"- 待主人审批：{safe_approval} 条（发送 {pfx}/记忆 待审 查看与审批）")
    lines.append(f"- 后台待巩固候选：{safe_pending} 条")

    # 5. 【风控与运行治理】
    lines.append("【风控与运行治理】")
    if public_risk_state is not None:
        breaker_until = int(getattr(public_risk_state, "breaker_open_until_ts", 0) or 0)
        cooldown_until = int(getattr(public_risk_state, "cooldown_until_ts", 0) or 0)
        failures = int(getattr(public_risk_state, "consecutive_failures", 0) or 0)
        quota_used = int(getattr(public_risk_state, "daily_quota_used", 0) or 0)
        trip_reason = str(getattr(public_risk_state, "last_trip_reason", "") or "").strip()
        if breaker_until > ts:
            reason_part = f"，原因:{trip_reason}" if trip_reason else ""
            risk_desc = f"熔断中（{_format_duration_compact(breaker_until - ts)}{reason_part}）"
        elif cooldown_until > ts:
            risk_desc = f"冷却中（{_format_duration_compact(cooldown_until - ts)}）"
        else:
            risk_desc = f"正常（连续失败 {failures} 次 | 今日公域配额已用 {quota_used}）"
    else:
        risk_desc = "正常（尚无公域风控记录）"
    lines.append(f"- 公域风控状态：{risk_desc}")

    if isinstance(token_budget_summary, Mapping) and token_budget_summary:
        used = int(token_budget_summary.get("used_tokens", 0) or 0)
        reserved = int(token_budget_summary.get("reserved_tokens", 0) or 0)
        daily_limit = int(token_budget_summary.get("daily_limit", 0) or 0)
        owner_reserve = int(token_budget_summary.get("owner_reserve", 0) or 0)
        budget_desc = (
            f"已用 {used} / 预留 {reserved} / 日上限 {daily_limit}（主人保底 {owner_reserve}）"
        )
    else:
        budget_desc = "暂无今日用量记录"
    lines.append(f"- 今日 Token 预算：{budget_desc}")

    adaptive_flag = "开" if adaptive_thinking_enabled else "关"
    clean_base_level = str(base_thinking_level or "low").strip() or "low"
    if isinstance(auto_web_search_summary, Mapping):
        aws_enabled = bool(auto_web_search_summary.get("enabled", False))
        aws_supported = bool(auto_web_search_summary.get("supported", False))
        aws_desc = (
            f"{'开' if aws_enabled else '关'}"
            f"（通道能力：{'支持' if aws_supported else '未支持/降级'}）"
        )
    else:
        aws_desc = "关"
    lines.append(
        f"- 治理开关：自适应思考 {adaptive_flag}（基准 {clean_base_level}） | 自动联网搜索 {aws_desc}"
    )

    return "\n".join(lines)


class AdminCommandsMixin:
    """封装 /状态 [详细]、/猫薄荷、/静音、/恢复、/清空上下文、/白名单 与 /b站 管理指令。"""

    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any: ...

    async def _handle_admin_commands(
        self, ctx: CommandContext, cmd: str, pfx: str, is_admin: bool
    ) -> bool:
        head, rest = self._split_cmd(cmd)
        if head not in _ADMIN_CMDS:
            return False
        if not is_admin:
            await self._reply(ctx, "呜喵，这个管理指令只有管理员才能用哦~")
            return True

        if head == "/静音" and not rest:
            self._muted_sessions.add(ctx.session_id)
            self.debouncer.clear_session(ctx.session_id)
            self.interjection.reset_group(ctx.session_id)
            self.actions.reset_session(ctx.session_id)
            await self._reply(ctx, f"好哒，我先乖乖闭麦潜水啦（管理员发 {pfx}/恢复 就能叫醒我）~")
            logger.info("管理员 %s 已静音会话 %s", ctx.user_id, ctx.session_id)
            return True

        if head == "/恢复" and not rest:
            self._muted_sessions.discard(ctx.session_id)
            await self._reply(ctx, "咻——我回来啦！随时待命喵~")
            logger.info("管理员 %s 已恢复会话 %s", ctx.user_id, ctx.session_id)
            return True

        if head == "/清空上下文" and not rest:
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

        if head in {"/状态", "/status"}:
            if not rest:
                await self._handle_status(ctx, pfx)
                return True
            if rest.lower() in {"详细", "detail", "full"}:
                await self._handle_detailed_status(ctx)
                return True
            if rest.lower() in {"看板", "dashboard"}:
                await self._handle_owner_dashboard(ctx, pfx)
                return True
            await self._reply(ctx, f"用法：{pfx}/状态 [详细|看板]")
            return True

        if head in {"/看板", "/dashboard"}:
            await self._handle_owner_dashboard(ctx, pfx)
            return True

        if head == "/猫薄荷" and not rest:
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

        if head == "/白名单":
            return await self._handle_whitelist_admin_commands(ctx, rest, pfx)

        if head == "/b站" and not ctx.is_public_channel:
            return await self._handle_bili_admin_commands(ctx, rest, pfx)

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
        self, ctx: CommandContext, rest: str, pfx: str
    ) -> bool:
        parts = rest.split(maxsplit=1) if rest else []
        sub = parts[0] if parts else ""
        raw_arg = parts[1].strip() if len(parts) > 1 else ""

        if not sub or sub == "看":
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

        env_ops: dict[str, tuple[str, bool, bool, str]] = {
            "加友军": ("BOT_PEER_USERS", True, True, "机器人友军"),
            "删友军": ("BOT_PEER_USERS", False, True, "机器人友军"),
            "加群": ("ALLOWED_GROUPS", True, False, "QQ 群白名单"),
            "删群": ("ALLOWED_GROUPS", False, False, "QQ 群白名单"),
            "加私聊": ("ALLOWED_PRIVATE_USERS", True, True, "QQ 私聊白名单"),
            "删私聊": ("ALLOWED_PRIVATE_USERS", False, True, "QQ 私聊白名单"),
        }
        spec = env_ops.get(sub)
        if spec is None:
            await self._reply(
                ctx,
                f"用法：{pfx}/白名单 [看 | 加群|删群 <群号> | 加私聊|删私聊|加友军|删友军 <QQ号/@人>]",
            )
            return True

        env_key, is_add, is_user, label = spec
        target = self._extract_target_id_arg(raw_arg, ctx, allow_at=is_user)
        if not target or (":" not in target and not target.isdigit()):
            usage = f"{pfx}/白名单 {sub} <QQ号/@人>" if is_user else f"{pfx}/白名单 {sub} <群号>"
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
            f"（发送 {pfx}/状态 详细 查看完整面板）",
        ]
        if self._is_owner_private_dashboard_allowed(ctx):
            dashboard_text = self._render_owner_dashboard_for_ctx(ctx)
            lines.extend(["", dashboard_text])
        await self._reply(ctx, "\n".join(lines))

    def _is_owner_private_dashboard_allowed(self, ctx: CommandContext) -> bool:
        """严格前置门禁：仅主人私聊且非公域允许查询并渲染个人看板。"""
        return bool(ctx.is_private and not ctx.is_public_channel and self._is_owner(ctx.user_id))

    def _render_owner_dashboard_for_ctx(self, ctx: CommandContext) -> str:
        """收集主人私聊看板所需只读摘要并交由纯函数 `format_owner_dashboard` 渲染。"""
        now_ts = int(time.time())
        state_snapshot: Any | None = None
        affect_summary: AffectReadonlySummary | None = None
        offline_gap_getter = getattr(self, "_get_offline_gap_detected", None)
        offline_gap = bool(offline_gap_getter()) if callable(offline_gap_getter) else False

        if self._state_engine is not None:
            state_snapshot = self._state_engine.get_state()
            if callable(getattr(self._state_engine, "get_affect_readonly_summary", None)):
                affect_summary = self._state_engine.get_affect_readonly_summary(
                    now_ts=now_ts,
                    enabled=bool(getattr(self.cfg, "enable_affect_flavors", True)),
                    offline_gap_detected=offline_gap,
                )

        prospective_notes: list[Any] = []
        needs_approval_count = 0
        pending_candidates_count = 0
        living_repo = getattr(self.memory, "living", None)
        if living_repo is not None:
            prospective_notes = list(
                living_repo.get_active_prospective_notes(ctx.session_id, now_ts=now_ts)
            )
            count_needs_approval = getattr(living_repo, "count_needs_approval_candidates", None)
            if callable(count_needs_approval):
                needs_approval_count = int(count_needs_approval(now_ts=now_ts))
            elif callable(getattr(living_repo, "list_needs_approval_candidates", None)):
                needs_approval_count = len(
                    living_repo.list_needs_approval_candidates(
                        limit=sys.maxsize,
                        now_ts=now_ts,
                        lazy_expire=False,
                    )
                )

            count_pending = getattr(living_repo, "count_pending_candidates", None)
            if callable(count_pending):
                pending_candidates_count = int(count_pending(now_ts=now_ts))
            elif callable(getattr(living_repo, "list_pending_candidates", None)):
                pending_candidates_count = len(
                    living_repo.list_pending_candidates(limit=sys.maxsize, now_ts=now_ts)
                )

        public_risk_state: Any | None = None
        runtime_state_repo = getattr(self.memory, "runtime_state", None)
        if runtime_state_repo is not None and callable(
            getattr(runtime_state_repo, "get_state", None)
        ):
            public_risk_state = runtime_state_repo.get_state(
                make_risk_global_session_id(BILI_PLATFORM_NAME)
            )

        token_budget_summary: dict[str, Any] | None = None
        token_budget = getattr(self.llm, "token_budget", None)
        if token_budget is not None and callable(getattr(token_budget, "get_daily_usage", None)):
            daily_usage = token_budget.get_daily_usage()
            if daily_usage is not None:
                token_budget_summary = {
                    "used_tokens": daily_usage.used_tokens,
                    "reserved_tokens": daily_usage.reserved_tokens,
                    "daily_limit": getattr(self.cfg, "token_budget_daily_limit", 0),
                    "owner_reserve": getattr(self.cfg, "token_budget_owner_reserve", 0),
                }
            else:
                token_budget_summary = {
                    "used_tokens": 0,
                    "reserved_tokens": 0,
                    "daily_limit": getattr(self.cfg, "token_budget_daily_limit", 0),
                    "owner_reserve": getattr(self.cfg, "token_budget_owner_reserve", 0),
                }

        auto_web_search = getattr(self, "_auto_web_search", None)
        if auto_web_search is not None and callable(
            getattr(auto_web_search, "get_status_summary", None)
        ):
            auto_web_search_summary = auto_web_search.get_status_summary()
        else:
            auto_web_search_summary = {
                "enabled": bool(getattr(self.cfg, "enable_auto_web_search", False)),
                "supported": False,
            }

        return format_owner_dashboard(
            state_snapshot=state_snapshot,
            affect_summary=affect_summary,
            prospective_notes=prospective_notes,
            needs_approval_count=needs_approval_count,
            pending_candidates_count=pending_candidates_count,
            public_risk_state=public_risk_state,
            token_budget_summary=token_budget_summary,
            adaptive_thinking_enabled=bool(getattr(self.cfg, "enable_adaptive_thinking", True)),
            base_thinking_level=str(getattr(self.cfg, "gemini_thinking_level", "low") or "low"),
            auto_web_search_summary=auto_web_search_summary,
            now_ts=now_ts,
            command_prefix=self.cfg.command_prefix,
        )

    async def _handle_owner_dashboard(self, ctx: CommandContext, pfx: str = "") -> None:
        del pfx
        if not self._is_owner_private_dashboard_allowed(ctx):
            await self._reply(ctx, "呜喵，个人状态看板仅限主人在私聊中查看哦~")
            return
        await self._reply(ctx, self._render_owner_dashboard_for_ctx(ctx))

    async def _handle_owner_dashboard_command(
        self,
        ctx: CommandContext,
        cmd: str,
        pfx: str,
    ) -> bool:
        """前置拦截 `/看板` 与 `/状态 看板`（严禁在权限校验前触发任何私密表或档案 SQL 查询）。"""
        head, rest = self._split_cmd(cmd)
        is_dashboard_cmd = head in {"/看板", "/dashboard"} or (
            head in {"/状态", "/status"} and rest.lower() in {"看板", "dashboard"}
        )
        if not is_dashboard_cmd:
            return False
        await self._handle_owner_dashboard(ctx, pfx)
        return True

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
        if self._is_owner_private_dashboard_allowed(ctx):
            lines.extend(["", self._render_owner_dashboard_for_ctx(ctx)])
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
