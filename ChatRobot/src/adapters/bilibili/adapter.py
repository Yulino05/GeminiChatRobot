"""Layer 2：B 站评论区双向外设适配器（极薄胶水层，组合 Layer 0 adapters/common + Layer 1 integrations/bilibili）。

安全默认策略（Phase 2 演练与 Phase 3 实弹共用）：
- `capabilities.is_public_channel=True`、`supports_proactive=False`、`supports_markdown=False`；
- 测试阶段锁定 `BILI_COMMENT_MODE=at_only`（仅响应 `@我的` 视频评论通知）与 `BILI_DRY_RUN=true`（不发评）；
- 任何风控码或连续失败仅熔断 B 站写通道为 6 小时只读模式，绝不影响 QQ 主通道。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from adapters.common import (
    CircuitBreaker,
    PollingRunner,
    ProcessedEventStore,
    RateLimitConfig,
    SlidingWindowRateLimiter,
    sanitize_reply_text,
)
from core.config import Settings
from core.identifiers import (
    ExternalMessageId,
    ExternalMessageIdInput,
    UserId,
    normalize_external_message_id,
)
from core.protocol import AdapterCapabilities, IncomingMessage, PlatformAdapter
from integrations.bilibili import (
    BILI_RISK_ERROR_CODES,
    BiliAtNotification,
    BiliAuthManager,
    BilibiliClient,
)

logger = logging.getLogger("jiqimao.adapter.bilibili")

_DEFAULT_CIRCUIT_BREAKER_SECONDS: float = 6 * 3600.0
_DEFAULT_MAX_REPLY_CHARS: int = 180
_DEFAULT_SEND_DELAY_RANGE: tuple[float, float] = (5.0, 15.0)
_MAX_PENDING_REPLY_META: int = 500
_MAX_NOTIFICATION_FAILURE_RETRIES: int = 3


@dataclass(frozen=True)
class DryRunCommentRecord:
    """`BILI_DRY_RUN=true` 演练模式下记录的拟发评快照（供日志审查与离线单测验证）。"""

    oid: int
    root: int
    parent: int
    sender_mid: str
    text: str
    created_at: float


class BilibiliAdapter(PlatformAdapter):
    """B 站评论区双向适配器：仅做通知轮询、安全护栏与协议转换，所有认知与人格由 BotBrain 负责。"""

    platform_name = "bilibili"
    capabilities = AdapterCapabilities(
        supports_proactive=False,
        proactive_window_hours=None,
        supports_markdown=False,
        is_public_channel=True,
    )

    def __init__(
        self,
        cfg: Settings,
        brain: Any,
        *,
        client: BilibiliClient | None = None,
        auth: BiliAuthManager | None = None,
        video_reader: Any = None,
        dedup_store: ProcessedEventStore | None = None,
        rate_limiter: SlidingWindowRateLimiter | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        on_risk_alert: Callable[[str], Awaitable[Any] | Any] | None = None,
        poll_interval_range: tuple[float, float] = (60.0, 90.0),
        send_delay_range: tuple[float, float] = _DEFAULT_SEND_DELAY_RANGE,
        max_reply_chars: int = _DEFAULT_MAX_REPLY_CHARS,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cfg = cfg
        self.brain = brain
        self.auth = auth or BiliAuthManager(cfg.bili_credentials_path)
        self.client = client or BilibiliClient(auth=self.auth, http_client=http_client)
        self._video_reader = video_reader or getattr(
            getattr(brain, "_video_watcher_skill", None),
            "reader",
            None,
        )
        self.dedup_store = dedup_store or ProcessedEventStore(
            cfg.runtime_dir / "bili_processed_events.json"
        )
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter(
            RateLimitConfig(
                min_global_interval_seconds=45.0,
                max_per_hour=5,
                max_per_day=15,
                per_user_cooldown_seconds=600.0,
                per_user_max_per_day=3,
                per_target_max_per_day=3,
                per_thread_max_total=1,
            )
        )
        self.circuit_breaker = circuit_breaker or CircuitBreaker(
            cooldown_seconds=_DEFAULT_CIRCUIT_BREAKER_SECONDS,
            max_consecutive_failures=2,
            trip_error_codes=BILI_RISK_ERROR_CODES,
        )
        self._on_risk_alert = on_risk_alert
        self._send_delay_range = send_delay_range
        self.max_reply_chars = max(20, int(max_reply_chars))
        self._pending_reply_meta: dict[ExternalMessageId, dict[str, Any]] = {}
        self._notification_failures: dict[str, int] = {}
        self._notification_skipped: set[str] = set()
        self.dry_run_records: list[DryRunCommentRecord] = []
        self._stop_event = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._risk_alert_message: str | None = None

        sleep_hours = getattr(
            getattr(getattr(brain, "state_engine", None), "knobs", None),
            "sleep_hours",
            (1, 8),
        )
        self.polling_runner = PollingRunner(
            poll_fn=self.poll_once,
            min_interval_seconds=poll_interval_range[0],
            max_interval_seconds=poll_interval_range[1],
            sleep_hours=sleep_hours,
        )
        if hasattr(brain, "register_adapter"):
            brain.register_adapter(self)

    @property
    def dry_run(self) -> bool:
        return bool(getattr(self.cfg, "bili_dry_run", True))

    @property
    def comment_mode(self) -> str:
        return str(getattr(self.cfg, "bili_comment_mode", "at_only") or "at_only").strip().lower()

    def _get_self_mid(self) -> str:
        creds = self.auth.load_credentials()
        return creds.dede_user_id if creds is not None else "0"

    def _is_allowed_notification(self, notif: BiliAtNotification, self_mid: str) -> tuple[bool, str]:
        if notif.sender_mid and notif.sender_mid == self_mid:
            return False, "self_message"
        if str(notif.rpid) in self._notification_skipped:
            return False, "failure_retry_limit"
        if self.dedup_store.contains(self.platform_name, notif.rpid):
            return False, "already_processed"

        allowed_users: set[str] = set(
            getattr(self.cfg, "bili_allowed_user_mids", set()) or set()
        )
        if allowed_users and notif.sender_mid not in allowed_users:
            return False, "user_not_in_whitelist"

        allowed_videos: set[str] = set(
            getattr(self.cfg, "bili_allowed_video_oids", set()) or set()
        )
        if allowed_videos:
            oid_match = str(notif.oid) in allowed_videos
            bvid_match = bool(notif.bvid) and (notif.bvid in allowed_videos)
            if not (oid_match or bvid_match):
                return False, "video_not_in_whitelist"

        return True, ""

    async def _build_objective_display_content(self, notif: BiliAtNotification) -> str:
        parts: list[str] = []
        if notif.bvid and self._video_reader is not None:
            try:
                report = await self._video_reader.read_video(
                    notif.bvid,
                    record_timeline=True,
                )
                author_part = f"（UP主:{report.author}）" if report.author else ""
                hooks_clean = [h.strip() for h in (report.hooks or ()) if h and h.strip()][:3]
                hooks_part = f"；关键看点: {'；'.join(hooks_clean)}" if hooks_clean else ""
                parts.append(
                    f"[视频客观摘要: 《{report.title}》{author_part}{report.summary}{hooks_part}]"
                )
            except Exception as exc:
                logger.debug("B 站评论区拉取视频摘要失败 (%s): %s", notif.bvid, exc)
        if not parts and notif.video_title:
            parts.append(f"[视频标题: 《{notif.video_title}》]")

        root_text = (notif.root_content or "").strip()
        parent_text = (notif.parent_content or "").strip()
        if root_text and root_text != notif.content:
            parts.append(f"[所在主评: {root_text[:120]}]")
        if parent_text and parent_text != notif.content and parent_text != root_text:
            parts.append(f"[被回复评论: {parent_text[:120]}]")

        if notif.content:
            parts.append(notif.content)
        return " ".join(parts).strip()

    def _store_pending_reply_meta(self, rpid: ExternalMessageIdInput, meta: dict[str, Any]) -> None:
        normalized_rpid = normalize_external_message_id(rpid)
        if normalized_rpid is None:
            return
        if len(self._pending_reply_meta) >= _MAX_PENDING_REPLY_META:
            drop_count = len(self._pending_reply_meta) // 2
            for old_key in list(self._pending_reply_meta.keys())[:drop_count]:
                self._pending_reply_meta.pop(old_key, None)
        self._pending_reply_meta[normalized_rpid] = meta

    async def poll_once(self) -> int:
        """执行一次 `@我的` 通知拉取与分发；返回本次进入大脑处理的通知条数。"""
        if self.comment_mode != "at_only":
            logger.debug("当前仅支持 at_only 轮询模式，按 at_only 执行拉取。")

        creds = self.auth.load_credentials()
        if creds is None:
            logger.warning("未找到有效的 B 站小号凭证（%s），跳过本次轮询。", self.cfg.bili_credentials_path)
            return 0

        self_mid = creds.dede_user_id
        notifications = await self.client.get_at_notifications(limit=20)
        processed_count = 0

        for notif in notifications:
            allowed, reason = self._is_allowed_notification(notif, self_mid)
            if not allowed:
                logger.debug("跳过 B 站 @ 通知 rpid=%s: %s", notif.rpid, reason)
                continue

            self._store_pending_reply_meta(
                notif.rpid,
                {
                    "oid": notif.oid,
                    "root": notif.root_rpid,
                    "parent": notif.rpid,
                    "sender_mid": notif.sender_mid,
                },
            )

            try:
                display_content = await self._build_objective_display_content(notif)
                incoming = IncomingMessage(
                    platform=self.platform_name,
                    session_id=f"bilibili:group:{notif.oid}",
                    target_id=str(notif.oid),
                    user_id=f"bilibili:user:{notif.sender_mid}",
                    self_id=f"bilibili:user:{self_mid}",
                    message_id=notif.rpid,
                    nickname=notif.sender_name,
                    text=notif.content,
                    display_content=display_content,
                    is_private=False,
                    is_at_bot=True,
                    reply_message_id=notif.rpid,
                    created_at=notif.created_at or int(time.time()),
                )
                await self.brain.handle_incoming(incoming, self)
            except Exception as exc:
                key = str(notif.rpid)
                attempts = self._notification_failures.get(key, 0) + 1
                if attempts >= _MAX_NOTIFICATION_FAILURE_RETRIES:
                    self._notification_failures.pop(key, None)
                    self._notification_skipped.add(key)
                    try:
                        self.dedup_store.mark_processed(self.platform_name, notif.rpid)
                    except Exception as mark_exc:
                        logger.warning(
                            "B 站通知 rpid=%s 达到失败上限但无法写入跳过标记: %s",
                            notif.rpid,
                            type(mark_exc).__name__,
                        )
                    logger.warning(
                        "B 站通知 rpid=%s 连续失败 %d 次，标记跳过: %s",
                        notif.rpid,
                        _MAX_NOTIFICATION_FAILURE_RETRIES,
                        type(exc).__name__,
                    )
                else:
                    self._notification_failures[key] = attempts
                    logger.warning(
                        "B 站通知 rpid=%s 处理失败，将重试 %d/%d: %s",
                        notif.rpid,
                        attempts,
                        _MAX_NOTIFICATION_FAILURE_RETRIES,
                        type(exc).__name__,
                    )
                continue

            try:
                self.dedup_store.mark_processed(self.platform_name, notif.rpid)
            except Exception as exc:
                key = str(notif.rpid)
                attempts = self._notification_failures.get(key, 0) + 1
                if attempts >= _MAX_NOTIFICATION_FAILURE_RETRIES:
                    self._notification_failures.pop(key, None)
                    self._notification_skipped.add(key)
                    logger.warning(
                        "B 站通知 rpid=%s 去重标记连续失败，已在本进程跳过: %s",
                        notif.rpid,
                        type(exc).__name__,
                    )
                else:
                    self._notification_failures[key] = attempts
                    logger.warning(
                        "B 站通知 rpid=%s 去重标记写入失败，将重试 %d/%d: %s",
                        notif.rpid,
                        attempts,
                        _MAX_NOTIFICATION_FAILURE_RETRIES,
                        type(exc).__name__,
                    )
                continue
            self._notification_failures.pop(str(notif.rpid), None)
            processed_count += 1

        return processed_count

    async def _emit_risk_alert(self, message: str) -> None:
        if self._on_risk_alert is None:
            return
        try:
            res = self._on_risk_alert(message)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:
            logger.warning("发送 B 站风控告警给 QQ 主人失败: %s", exc)

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        alert_message: str | None = None
        async with self._send_lock:
            self._risk_alert_message = None
            result = await self._send_text_unlocked(
                target_id=target_id,
                text=text,
                is_private=is_private,
                reply_message_id=reply_message_id,
            )
            alert_message = self._risk_alert_message
        if alert_message:
            await self._emit_risk_alert(alert_message)
        return result

    async def _send_text_unlocked(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        if is_private:
            logger.debug("B 站评论区适配器不支持私聊发送，已忽略。")
            return None

        clean_text = sanitize_reply_text(
            text,
            max_chars=self.max_reply_chars,
            strip_urls=True,
        )
        if not clean_text:
            return None

        if self.circuit_breaker.is_open():
            rem = self.circuit_breaker.remaining_seconds()
            logger.warning(
                "B 站写通道处于风控熔断只读期（剩余 %.0fs），拦截本次发评 (oid=%s)。",
                rem,
                target_id,
            )
            return None

        normalized_reply_id = normalize_external_message_id(reply_message_id)
        meta = self._pending_reply_meta.get(normalized_reply_id or "") or {}
        try:
            oid = int(meta.get("oid") or target_id)
        except (TypeError, ValueError):
            logger.warning("无效的 B 站视频 oid=%r，取消发评。", target_id)
            return None

        try:
            root = int(meta.get("root") or normalized_reply_id or 0)
            parent = int(meta.get("parent") or normalized_reply_id or 0)
        except (TypeError, ValueError):
            logger.warning("无效的 B 站评论 ID=%r，取消发评。", normalized_reply_id)
            return None
        sender_mid = str(meta.get("sender_mid") or "")

        decision = self.rate_limiter.check(
            user_id=sender_mid,
            target_id=str(oid),
            thread_id=str(root) if root > 0 else "",
        )
        if not decision.allowed:
            logger.info(
                "B 站发评被限流器拦截 (oid=%d, reason=%s, retry_after=%.0fs)。",
                oid,
                decision.reason,
                decision.retry_after_seconds,
            )
            return None

        # 演练模式：完整走完拉取→看视频→LLM→清洗→限流，但绝不调用发评 API
        if self.dry_run:
            self.rate_limiter.record(
                user_id=sender_mid,
                target_id=str(oid),
                thread_id=str(root) if root > 0 else "",
            )
            rec = DryRunCommentRecord(
                oid=oid,
                root=root,
                parent=parent,
                sender_mid=sender_mid,
                text=clean_text,
                created_at=time.time(),
            )
            self.dry_run_records.append(rec)
            if reply_message_id is not None:
                self._pending_reply_meta.pop(normalized_reply_id or "", None)
            logger.info(
                "[BILI_DRY_RUN] 拟回复 B 站评论 oid=%d root=%d parent=%d user=%s: %s",
                oid,
                root,
                parent,
                sender_mid,
                clean_text,
            )
            return normalize_external_message_id(900_000_000 + len(self.dry_run_records))

        low, high = self._send_delay_range
        if high > 0:
            await asyncio.sleep(random.uniform(low, high) if high > low else low)

        res = await self.client.post_comment(
            oid=oid,
            message=clean_text,
            root=root,
            parent=parent,
        )
        if res.ok:
            self.circuit_breaker.record_success()
            self.rate_limiter.record(
                user_id=sender_mid,
                target_id=str(oid),
                thread_id=str(root) if root > 0 else "",
            )
            if reply_message_id is not None:
                self._pending_reply_meta.pop(normalized_reply_id or "", None)
            toast_hint = f" toast={res.success_toast!r}" if res.success_toast else ""
            action_hint = f" action={res.success_action}" if res.success_action else ""
            logger.debug(
                "已发送 B 站评论回复 oid=%d rpid=%s%s%s: %s",
                oid,
                res.rpid,
                toast_hint,
                action_hint,
                clean_text,
            )
            return normalize_external_message_id(res.rpid or 1)

        err_code = res.http_status if res.http_status == 412 else res.code
        tripped = self.circuit_breaker.record_failure(
            error_code=err_code,
            reason=f"http={res.http_status} code={res.code} msg={res.message}",
        )
        logger.warning(
            "B 站发评失败 (oid=%d, http=%d, code=%d, msg=%s, tripped=%s)",
            oid,
            res.http_status,
            res.code,
            res.message,
            tripped,
        )
        if tripped:
            self._risk_alert_message = (
                f"【B 站外设风控熔断告警】发评接口返回异常（HTTP {res.http_status} / code={res.code} / {res.message}），"
                "已自动将 B 站写通道切换为 6 小时只读模式，QQ 主通道不受影响。"
            )
        return None

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
    ) -> ExternalMessageId | None:
        # B 站评论区暂不支持机器人直接发图，静默忽略
        return None

    async def run_forever(self) -> None:
        logger.info(
            "B 站评论区外设已启动（mode=%s, dry_run=%s, 凭证=%s）",
            self.comment_mode,
            self.dry_run,
            self.cfg.bili_credentials_path,
        )
        await self.polling_runner.run_forever(stop_event=self._stop_event)

    async def close(self) -> None:
        self._stop_event.set()
        async with self._send_lock:
            await self.client.aclose()
