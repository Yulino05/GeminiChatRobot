"""QQ 侧 B 站普通与管理斜杠指令处理器（严格不在 B 站公开评论区暴露）。"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from platform_constants import BILI_SOURCE_PLATFORM
from skills.video_watcher.protocols import SourceVideoRef

if TYPE_CHECKING:
    from core.commands.handler import CommandContext

logger = logging.getLogger("core.commands")


class BilibiliCommandsMixin:
    """封装 QQ 侧 B 站普通指令（/看视频、/搜B站）与管理员运维指令。"""

    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any: ...

    async def _handle_bili_user_commands(self, ctx: CommandContext, cmd: str, pfx: str) -> bool:
        """QQ 侧普通用户 B 站指令（/看视频、/搜B站），绝不在 B 站公开评论区暴露。"""
        if ctx.is_public_channel:
            return False

        if cmd == "/看视频" or cmd.startswith("/看视频 "):
            arg = cmd[len("/看视频") :].strip()
            if not arg and ctx.reply_message_id is not None and ctx.resolve_quoted_text is not None:
                try:
                    arg = (await ctx.resolve_quoted_text(ctx.reply_message_id)).strip()
                except Exception as exc:
                    logger.debug(
                        "/看视频 拉取引用消息失败 (reply_id=%s): %s", ctx.reply_message_id, exc
                    )
                    arg = ""
            if not arg:
                await self._reply(
                    ctx,
                    f"用法：{pfx}/看视频 <BV号或B站视频链接>（也可直接引用含 B 站链接的消息发 {pfx}/看视频）",
                )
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
                reader = getattr(skill, "reader", None)
                if reader is None:
                    raise RuntimeError("VideoWatcherReader 未初始化")
                bvid = bvids[0]
                source_url = f"https://www.bilibili.com/video/{bvid}"
                report = await reader.read_video(
                    SourceVideoRef(BILI_SOURCE_PLATFORM, bvid, source_url),
                    source_url=source_url,
                    record_timeline=True,
                )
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
                    out_lines.append(
                        f"{idx}. 《{item.title}》({item.author})\n   {item.source_url}"
                    )
                await self._reply(ctx, "\n".join(out_lines))
                self._on_reply_increment()
                return True

        return False

    async def _handle_bili_admin_commands(self, ctx: CommandContext, cmd: str, pfx: str) -> bool:
        if ctx.is_public_channel:
            return False
        if not self._is_admin(ctx.user_id):
            await self._reply(ctx, "呜喵，这个管理指令只有管理员才能用哦~")
            return True

        low_cmd = cmd.lower()

        if low_cmd == "/b站待审":
            bili_adapter = self._get_adapter("bilibili") if self._get_adapter else None
            if bili_adapter is None or not hasattr(bili_adapter, "list_pending_approvals"):
                await self._reply(ctx, "当前未挂载 B 站评论外设呢~")
                return True
            now_ts = int(time.time())
            pending = bili_adapter.list_pending_approvals(now_ts=now_ts)
            if not pending:
                await self._reply(ctx, "当前没有待审批的 B 站评论草稿喵~")
                return True
            out_lines = [f"【B 站待审评论队列（共 {len(pending)} 条）】"]
            for idx, item in enumerate(pending, start=1):
                kind_label = "自主主评论" if item.kind == "main_comment" else "评论回复"
                rem_min = max(1, (int(item.expires_at) - now_ts + 59) // 60)
                target_desc = item.target_hint or "B 站视频评论区"
                preview = item.text[:60] + ("…" if len(item.text) > 60 else "")
                out_lines.append(
                    f"{idx}. [{item.approval_id}] {kind_label} | {target_desc}（剩余约 {rem_min} 分钟）\n"
                    f"   内容：{preview}"
                )
            out_lines.append(f"审批指令：{pfx}/b站通过 <ID> 或 {pfx}/b站拒绝 <ID>")
            await self._reply(ctx, "\n".join(out_lines))
            return True

        if low_cmd == "/b站通过" or low_cmd.startswith("/b站通过 "):
            arg = cmd[len("/b站通过") :].strip()
            if not arg:
                await self._reply(
                    ctx,
                    f"用法：{pfx}/b站通过 <审批ID>（发 {pfx}/b站待审 查看待审队列）",
                )
                return True
            bili_adapter = self._get_adapter("bilibili") if self._get_adapter else None
            if bili_adapter is None or not hasattr(bili_adapter, "approve_pending_comment"):
                await self._reply(ctx, "当前未挂载 B 站评论外设呢~")
                return True
            res = await bili_adapter.approve_pending_comment(arg)
            if res.ok and res.status == "sent":
                await self._reply(
                    ctx,
                    f"已审批通过并成功发布 B 站评论（ID={res.approval_id}，rpid={res.external_id}）喵~",
                )
                return True
            if res.status == "not_found":
                await self._reply(ctx, f"未找到待审评论 ID「{arg}」，请发 {pfx}/b站待审 核对~")
                return True
            if res.status == "expired":
                await self._reply(
                    ctx,
                    f"待审评论「{res.approval_id}」已超过有效期自动过期，不能再发送啦~",
                )
                return True
            if res.status == "already_processed":
                await self._reply(
                    ctx,
                    f"待审评论「{res.approval_id}」已处理过（状态：{res.item_status}），不能重复发送~",
                )
                return True
            if res.status == "breaker_open":
                await self._reply(
                    ctx,
                    f"当前 B 站写通道处于风控熔断只读期，未执行发送，条目「{res.approval_id}」仍保留为待审~",
                )
                return True
            if res.status == "rate_limited":
                await self._reply(
                    ctx,
                    f"当前触发 B 站发评限流保护，未执行发送，条目「{res.approval_id}」仍保留为待审，稍后可重试~",
                )
                return True
            await self._reply(
                ctx,
                f"审批通过但发评接口返回失败（{res.status}），条目「{res.approval_id}」已标记为 failed~",
            )
            return True

        if low_cmd == "/b站拒绝" or low_cmd.startswith("/b站拒绝 "):
            arg = cmd[len("/b站拒绝") :].strip()
            if not arg:
                await self._reply(
                    ctx,
                    f"用法：{pfx}/b站拒绝 <审批ID>（发 {pfx}/b站待审 查看待审队列）",
                )
                return True
            bili_adapter = self._get_adapter("bilibili") if self._get_adapter else None
            if bili_adapter is None or not hasattr(bili_adapter, "reject_pending_comment"):
                await self._reply(ctx, "当前未挂载 B 站评论外设呢~")
                return True
            res = bili_adapter.reject_pending_comment(arg)
            if res.ok and res.status == "rejected":
                await self._reply(ctx, f"已拒绝并丢弃 B 站待审评论（ID={res.approval_id}）~")
                return True
            if res.status == "not_found":
                await self._reply(ctx, f"未找到待审评论 ID「{arg}」，请发 {pfx}/b站待审 核对~")
                return True
            if res.status == "expired":
                await self._reply(ctx, f"待审评论「{res.approval_id}」已过期失效~")
                return True
            await self._reply(
                ctx,
                f"待审评论「{res.approval_id}」已处理过（状态：{res.item_status}），无需重复拒绝~",
            )
            return True

        if low_cmd == "/b站状态":
            bili_adapter = self._get_adapter("bilibili") if self._get_adapter else None
            cred_status = "未登录/缺失"
            try:
                auth = getattr(bili_adapter, "auth", None)
                load_credentials = getattr(auth, "load_credentials", None)
                credentials = load_credentials() if callable(load_credentials) else None
                if credentials is not None:
                    sessdata = str(getattr(credentials, "sessdata", "")).strip()
                    dede_user_id = str(getattr(credentials, "dede_user_id", "")).strip()
                    if sessdata and dede_user_id:
                        cred_status = f"有效 (UID={dede_user_id})"
            except Exception:
                cred_status = "读取异常"

            cfg_risk_mode = str(getattr(self.cfg, "risk_kernel_mode", "shadow") or "shadow")
            risk_line = f"{cfg_risk_mode}（未挂载外设）"
            quota_line = "未挂载外设"
            cb_line = "未挂载外设"
            if bili_adapter is not None:
                get_snap = getattr(bili_adapter, "get_risk_status_snapshot", None)
                if callable(get_snap):
                    snap = get_snap()
                    risk_line = (
                        f"{snap.risk_kernel_mode}（今日核心配额 已用 "
                        f"{snap.daily_quota_used}/{snap.daily_quota_limit}，余 {snap.daily_quota_remaining}）"
                    )
                    if snap.risk_kernel_mode == "active":
                        quota_line = (
                            f"小时余 {snap.hour_remaining}/{snap.hour_limit} | "
                            f"日余 {snap.daily_quota_remaining}/{snap.daily_quota_limit}"
                        )
                    else:
                        rl = getattr(bili_adapter, "rate_limiter", None)
                        if rl is not None and hasattr(rl, "quota_summary"):
                            q = rl.quota_summary()
                            quota_line = (
                                f"小时余 {q['remaining_hour']}/{q['max_hour']} | "
                                f"日余 {q['remaining_day']}/{q['max_day']}"
                            )
                    if snap.breaker_open:
                        cb_line = f"熔断只读中（剩余 {snap.breaker_remaining_seconds}s）"
                    else:
                        cb_line = "正常"
                else:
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
                f"- 风控内核：{risk_line}",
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
                await self._reply(
                    ctx, "已开启 B 站演练模式（BILI_DRY_RUN=true，仅记日志不发评，已热生效）~"
                )
                return True
            if arg in {"关", "off", "false", "0"}:
                self.cfg.update_env_key("BILI_DRY_RUN", "false")
                self._sync_after_env_update()
                await self._reply(
                    ctx, "已关闭 B 站演练模式（BILI_DRY_RUN=false，实弹发评已热生效）~"
                )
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
            trip_fn = getattr(bili_adapter, "trip_breaker", None)
            if callable(trip_fn):
                dec = trip_fn("admin_manual_readonly")
                rem_sec = int(getattr(dec, "breaker_remaining_seconds", 0) or 0)
                rem_hint = f"（剩余 {rem_sec}s）" if rem_sec > 0 else ""
            else:
                bili_adapter.circuit_breaker.trip("admin_manual_readonly")
                rem_hint = ""
            await self._reply(
                ctx,
                f"已手动熔断 B 站写通道{rem_hint}，切换为只读模式（发 /B站恢复 可解除）~",
            )
            return True

        if low_cmd == "/b站恢复":
            bili_adapter = self._get_adapter("bilibili") if self._get_adapter else None
            if bili_adapter is None or getattr(bili_adapter, "circuit_breaker", None) is None:
                await self._reply(ctx, "当前未挂载 B 站评论外设呢~")
                return True
            reset_fn = getattr(bili_adapter, "reset_breaker", None)
            if callable(reset_fn):
                reset_fn()
            else:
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
                await self._reply(
                    ctx, "本轮没刷到新的高分兴趣未看视频呢（确认有兴趣词或稍后再试）~"
                )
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
                    await self._reply(
                        ctx, f"刚刷到《{report.title}》，已经把视频直链悄悄私聊发给主公啦~"
                    )
                else:
                    await self._reply(
                        ctx,
                        f"刚刷到《{report.title}》并已写入小本本（当前未连 QQ 私聊通道，无法自动推送）~",
                    )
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
