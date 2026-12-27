"""Layer 2：B 站评论区双向外设适配器（极薄胶水层，组合 Layer 0 adapters/common + Layer 1 integrations/bilibili）。

安全默认策略（Phase 2 只读与 Phase 3 公开互动共用）：
- `capabilities.is_public_channel=True`、`supports_proactive=False`、`supports_markdown=False`；
- 默认 `BILI_COMMENT_MODE=at_only`，显式切换到 `reply_and_at` 后才处理线程内路人回复与自主评论；
- `BILI_DRY_RUN=true` 时完整生成主评论和嵌套回复演练记录，但不调用发评接口；
- 任何风控码或连续失败仅熔断 B 站写通道为 6 小时只读模式，绝不影响 QQ 主通道。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

from adapters.bilibili.thread_store import BiliThreadRef, BiliThreadStore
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
    BiliReplyNotification,
    CredentialRefreshResult,
)
from platform_constants import BILI_PLATFORM_NAME, BILI_SOURCE_PLATFORM
from skills.video_watcher.protocols import SourceVideoRef, VideoReportReader

logger = logging.getLogger("muai.bili.adapter")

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


@dataclass(frozen=True)
class BiliSendResult:
    """脱敏的 B 站发评结果，供适配器内部调用方区分失败边界。"""

    ok: bool
    status: Literal[
        "dry_run", "sent", "rate_limited", "breaker_open",
        "http_412", "network_error", "rejected",
    ]
    external_id: str | None = None

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return self.external_id == other
        if not isinstance(other, BiliSendResult):
            return NotImplemented
        return (
            self.ok == other.ok
            and self.status == other.status
            and self.external_id == other.external_id
        )


class BilibiliAdapter(PlatformAdapter):
    """B 站评论区双向适配器：仅做通知轮询、安全护栏与协议转换，所有认知与人格由 BotBrain 负责。"""

    platform_name = BILI_PLATFORM_NAME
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
        video_reader: VideoReportReader | None = None,
        dedup_store: ProcessedEventStore | None = None,
        rate_limiter: SlidingWindowRateLimiter | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        on_risk_alert: Callable[[str], Awaitable[Any] | Any] | None = None,
        poll_interval_range: tuple[float, float] = (60.0, 90.0),
        send_delay_range: tuple[float, float] = _DEFAULT_SEND_DELAY_RANGE,
        max_reply_chars: int = _DEFAULT_MAX_REPLY_CHARS,
        thread_store: BiliThreadStore | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cfg = cfg
        self.brain = brain
        self.auth = auth or BiliAuthManager(cfg.bili_credentials_path)
        self.client = client or BilibiliClient(auth=self.auth, http_client=http_client)
        self._video_reader = video_reader
        self.thread_store = thread_store or BiliThreadStore(
            cfg.runtime_dir / "bili_thread_store.json"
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
                per_thread_max_total=max(
                    1, int(getattr(cfg, "bili_thread_max_replies", 2) or 2)
                ),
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
        self._pending_public_tokens: dict[ExternalMessageId, dict[str, Any]] = {}
        self._notification_failures: dict[str, int] = {}
        self._notification_skipped: set[str] = set()
        self.dry_run_records: list[DryRunCommentRecord] = []
        self._stop_event = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._closed = False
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

    async def refresh_credentials_if_needed(self, *, force: bool = False) -> CredentialRefreshResult:
        """续期 B 站凭证并通过注入回调发送脱敏结果。"""

        client_getter = getattr(self.client, "_get_client", None)
        if client_getter is None:
            result = CredentialRefreshResult(False, "client_unavailable")
        else:
            try:
                result = await self.auth.refresh_credentials(client_getter(), force=force)
            except Exception:
                result = CredentialRefreshResult(False, "network_error")
        if result.ok:
            message = "B 站凭证续期成功，后续评论区服务可以继续运行。"
        elif result.status == "not_needed":
            return result
        else:
            message = (
                f"B 站凭证续期未完成（{result.reason}）。请在受控环境重新登录或检查凭证，"
                "当前不会伪造续期成功状态。"
            )
        await self._emit_risk_alert(message)
        return result

    def _is_allowed_notification(
        self,
        notif: BiliAtNotification | BiliReplyNotification,
        self_mid: str,
        *,
        is_passerby_reply: bool = False,
    ) -> tuple[bool, str]:
        if notif.sender_mid and notif.sender_mid == self_mid:
            return False, "self_message"
        if str(notif.rpid) in self._notification_skipped:
            return False, "failure_retry_limit"
        if self.dedup_store.contains(self.platform_name, notif.rpid):
            return False, "already_processed"

        allowed_users: set[str] = set(getattr(self.cfg, "bili_allowed_user_mids", set()) or set())
        # 主动 @ 受用户白名单限制，已经归属机器人线程的路人回复不受此限制。
        if not is_passerby_reply and allowed_users and notif.sender_mid not in allowed_users:
            return False, "user_not_in_whitelist"

        allowed_videos: set[str] = set(
            getattr(self.cfg, "bili_allowed_video_oids", set()) or set()
        )
        if is_passerby_reply and not allowed_videos:
            return False, "video_whitelist_empty"
        if allowed_videos:
            oid_match = str(notif.oid) in allowed_videos
            bvid_match = bool(notif.bvid) and (notif.bvid in allowed_videos)
            if not (oid_match or bvid_match):
                return False, "video_not_in_whitelist"

        return True, ""

    def _report_video_is_allowed(self, report: Any, oid: int) -> bool:
        allowed_videos: set[str] = set(getattr(self.cfg, "bili_allowed_video_oids", set()) or set())
        if not allowed_videos:
            return False
        source_id = str(getattr(report, "source_id", "") or "").strip()
        cache_key = str(getattr(report, "cache_key", "") or "").strip()
        return bool(
            str(oid) in allowed_videos
            or source_id in allowed_videos
            or cache_key in allowed_videos
        )

    def _new_public_token(self) -> ExternalMessageId:
        return f"bili-msg-{secrets.token_urlsafe(18)}"

    def _pending_meta_for_token(self, token: ExternalMessageId) -> dict[str, Any] | None:
        meta = self._pending_public_tokens.get(token)
        if meta is not None:
            return meta
        # 保持旧版调用方以原始 rpid 作为 reply_message_id 时的兼容行为，
        # 新入站消息永远使用 public_token。
        meta = self._pending_reply_meta.get(token)
        if meta is not None:
            return meta
        for key, value in self._pending_reply_meta.items():
            if str(key) == token:
                return value
        return None

    def _public_token_for_notification(
        self,
        notif: BiliAtNotification | BiliReplyNotification,
        *,
        owned_ref: BiliThreadRef | None,
    ) -> ExternalMessageId:
        if owned_ref is not None:
            token = owned_ref.public_token
            self._pending_public_tokens[token] = {
                "oid": notif.oid,
                "root": notif.root_rpid,
                "parent": notif.rpid,
                "sender_mid": notif.sender_mid,
            }
            return token
        token = self._new_public_token()
        self._pending_public_tokens[token] = {
            "oid": notif.oid,
            "root": notif.root_rpid,
            "parent": notif.parent_rpid or notif.rpid,
            "sender_mid": notif.sender_mid,
        }
        if len(self._pending_public_tokens) > _MAX_PENDING_REPLY_META:
            for old_key in list(self._pending_public_tokens)[: len(self._pending_public_tokens) // 2]:
                self._pending_public_tokens.pop(old_key, None)
        return token

    async def _build_objective_display_content(
        self, notif: BiliAtNotification | BiliReplyNotification
    ) -> str:
        parts: list[str] = []
        if notif.bvid and self._video_reader is not None:
            try:
                report = await self._video_reader.read_video(
                    SourceVideoRef(BILI_SOURCE_PLATFORM, notif.bvid),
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
        """执行一次公开通知轮询，所有进入核心的评论 ID 都先转换为 token。"""

        creds = self.auth.load_credentials()
        if creds is None:
            logger.warning("未找到有效的 B 站小号凭证（%s），跳过本次轮询。", self.cfg.bili_credentials_path)
            return 0

        self_mid = creds.dede_user_id
        notification_items: list[tuple[BiliAtNotification | BiliReplyNotification, bool]] = [
            (notif, False) for notif in await self.client.get_at_notifications(limit=20)
        ]
        if self.comment_mode == "reply_and_at":
            get_replies = getattr(self.client, "get_reply_notifications", None)
            if get_replies is not None:
                reply_notifications = await get_replies(limit=20)
                notification_items.extend((notif, True) for notif in reply_notifications)
        processed_count = 0
        seen_rpids: set[int] = set()

        for notif, is_reply_notification in notification_items:
            if notif.rpid in seen_rpids:
                continue
            seen_rpids.add(notif.rpid)
            owned_ref = self.thread_store.owns(notif.oid, notif.root_rpid, notif.parent_rpid)
            if is_reply_notification and owned_ref is None:
                logger.debug("跳过未归属 B 站线程的路人回复 rpid=%s", notif.rpid)
                continue
            allowed, reason = self._is_allowed_notification(
                notif,
                self_mid,
                is_passerby_reply=is_reply_notification and owned_ref is not None,
            )
            if not allowed:
                logger.debug("跳过 B 站 @ 通知 rpid=%s: %s", notif.rpid, reason)
                continue

            public_token = self._public_token_for_notification(notif, owned_ref=owned_ref)
            self._store_pending_reply_meta(
                notif.rpid,
                {
                    "oid": notif.oid,
                    "root": notif.root_rpid,
                    "parent": notif.rpid,
                    "sender_mid": notif.sender_mid,
                    "cache_key": f"video:{BILI_SOURCE_PLATFORM}:{notif.bvid}" if notif.bvid else "",
                },
            )

            try:
                display_content = await self._build_objective_display_content(notif)
                incoming = IncomingMessage(
                    platform=self.platform_name,
                    session_id=f"bilibili:group:{notif.oid}",
                    target_id=public_token,
                    user_id=f"bilibili:user:{notif.sender_mid}",
                    self_id=f"bilibili:user:{self_mid}",
                    message_id=public_token,
                    nickname=notif.sender_name,
                    text=notif.content,
                    display_content=display_content,
                    is_private=False,
                    # 线程归属本身是 B 站公开互动的显式触发信号，
                    # 让核心公共门控按直接回复处理，即使路人没有输入 @。
                    is_at_bot=(not is_reply_notification) or owned_ref is not None,
                    reply_message_id=public_token,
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
        """兼容 ``ChannelAdapter`` 的统一发送入口，目标值必须是 public_token。"""
        result = await self.send_thread_reply(
            public_token=target_id,
            text=text,
            reply_message_id=reply_message_id,
            is_private=is_private,
        )
        return result.external_id if result.ok else None

    async def send_thread_reply(
        self,
        *,
        public_token: str,
        text: str,
        reply_message_id: ExternalMessageIdInput = None,
        is_private: bool = False,
    ) -> BiliSendResult:
        """通过不透明 token 恢复线程并发送评论回复。"""
        alert_message: str | None = None
        async with self._send_lock:
            self._risk_alert_message = None
            result = await self._send_text_unlocked(
                target_id=public_token,
                text=text,
                is_private=is_private,
                reply_message_id=reply_message_id,
            )
            alert_message = self._risk_alert_message
        if alert_message:
            await self._emit_risk_alert(alert_message)
        return result

    async def maybe_comment_on_browsed_video(self, report: Any) -> ExternalMessageId | None:
        """仅由 B 站专用自主浏览回调调用，发布一条主评论并登记线程。"""

        if not bool(getattr(self.cfg, "enable_bilibili_adapter", False)):
            return None
        if self.comment_mode != "reply_and_at":
            logger.debug("B 站公开互动模式未开启，跳过自主评论。")
            return None
        if str(getattr(report, "source_platform", BILI_SOURCE_PLATFORM) or "") != BILI_SOURCE_PLATFORM:
            return None
        source_id = str(getattr(report, "source_id", "") or "").strip()
        if not source_id:
            return None
        get_video_info = getattr(self.client, "get_video_info", None)
        if get_video_info is None:
            return None
        try:
            info = await get_video_info(source_id)
            oid = int(getattr(info, "aid", 0) or 0)
        except Exception as exc:
            logger.debug("自主评论读取 B 站视频 oid 失败: %s", type(exc).__name__)
            return None
        if oid <= 0 or not self._report_video_is_allowed(report, oid):
            logger.info("自主评论跳过未授权 B 站视频 source_id=%s", source_id)
            return None

        owner_uid = str(getattr(self.cfg, "bili_owner_uid", "") or "").strip()
        get_user_name = getattr(self.client, "get_user_name", None)
        if not owner_uid or get_user_name is None:
            return None
        try:
            owner_name = await get_user_name(owner_uid)
        except Exception as exc:
            logger.debug("查询 B 站主人公开昵称失败: %s", type(exc).__name__)
            return None
        if not owner_name:
            return None

        viewpoint = str(getattr(report, "summary", "") or "").strip()
        if not viewpoint:
            viewpoint = str(getattr(report, "title", "") or "").strip()
        viewpoint = viewpoint[:110].strip()
        if not viewpoint:
            return None
        clean_text = sanitize_reply_text(
            f"@{owner_name} {viewpoint}",
            max_chars=self.max_reply_chars,
            strip_urls=True,
        )
        if not clean_text or self.circuit_breaker.is_open():
            return None

        async with self._send_lock:
            decision = self.rate_limiter.check(
                user_id=owner_uid,
                target_id=str(oid),
                thread_id="",
            )
            if not decision.allowed:
                return None
            if self.dry_run:
                self.rate_limiter.record(user_id=owner_uid, target_id=str(oid), thread_id="")
                self.dry_run_records.append(
                    DryRunCommentRecord(
                        oid=oid,
                        root=0,
                        parent=0,
                        sender_mid=owner_uid,
                        text=clean_text,
                        created_at=time.time(),
                    )
                )
                logger.info("[BILI_DRY_RUN] 拟发布自主主评论 oid=%d: %s", oid, clean_text)
                return normalize_external_message_id(900_000_000 + len(self.dry_run_records))

            low, high = self._send_delay_range
            if high > 0:
                await asyncio.sleep(random.uniform(low, high) if high > low else low)
            result = await self.client.post_comment(oid=oid, message=clean_text, root=0, parent=0)
            if not result.ok or not result.rpid:
                err_code = result.http_status if result.http_status == 412 else result.code
                tripped = self.circuit_breaker.record_failure(
                    error_code=err_code,
                    reason=f"http={result.http_status} code={result.code} msg={result.message}",
                )
                if tripped:
                    self._risk_alert_message = (
                        f"【B 站外设风控熔断告警】自主发评接口返回异常（HTTP {result.http_status} / code={result.code} / {result.message}），"
                        "已自动将 B 站写通道切换为 6 小时只读模式。"
                    )
                    await self._emit_risk_alert(self._risk_alert_message)
                return None
            self.circuit_breaker.record_success()
            self.rate_limiter.record(user_id=owner_uid, target_id=str(oid), thread_id="")
            ref = self.thread_store.register(
                oid=oid,
                bot_rpid=int(result.rpid),
                root_rpid=int(result.rpid),
                parent_rpid=int(result.rpid),
                cache_key=str(getattr(report, "cache_key", "") or ""),
            )
            if ref is None:
                logger.warning("B 站主评论成功但线程归属无法落盘 oid=%d rpid=%s", oid, result.rpid)
            return normalize_external_message_id(result.rpid)

    async def _send_text_unlocked(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> BiliSendResult:
        if is_private:
            logger.debug("B 站评论区适配器不支持私聊发送，已忽略。")
            return BiliSendResult(False, "rejected")

        clean_text = sanitize_reply_text(
            text,
            max_chars=self.max_reply_chars,
            strip_urls=True,
        )
        if not clean_text:
            return BiliSendResult(False, "rejected")

        if self.circuit_breaker.is_open():
            rem = self.circuit_breaker.remaining_seconds()
            logger.warning(
                "B 站写通道处于风控熔断只读期（剩余 %.0fs），拦截本次发评 (oid=%s)。",
                rem,
                target_id,
            )
            return BiliSendResult(False, "breaker_open")

        normalized_reply_id = normalize_external_message_id(reply_message_id)
        token = normalize_external_message_id(target_id) or ""
        meta = self._pending_meta_for_token(normalized_reply_id or token) or {}
        ref = self.thread_store.resolve_public_token(token)
        if ref is None and normalized_reply_id:
            ref = self.thread_store.resolve_public_token(normalized_reply_id)

        if ref is not None:
            oid = ref.oid
            root = ref.root_rpid
            try:
                parent = int(meta.get("parent") or ref.parent_rpid)
            except (TypeError, ValueError):
                parent = ref.parent_rpid
        else:
            if not meta:
                logger.warning("未找到 B 站公开线程 token，取消发评。")
                return BiliSendResult(False, "rejected")
            try:
                oid = int(meta.get("oid") or target_id)
            except (TypeError, ValueError):
                logger.warning("无效的 B 站公开线程 token，取消发评。")
                return BiliSendResult(False, "rejected")
            try:
                root = int(meta.get("root") or normalized_reply_id or 0)
                parent = int(meta.get("parent") or normalized_reply_id or 0)
            except (TypeError, ValueError):
                logger.warning("无效的 B 站评论线程，取消发评。")
                return BiliSendResult(False, "rejected")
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
            return BiliSendResult(False, "rate_limited")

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
                self._pending_public_tokens.pop(normalized_reply_id or "", None)
            self._pending_public_tokens.pop(token, None)
            logger.info(
                "[BILI_DRY_RUN] 拟回复 B 站评论 oid=%d root=%d parent=%d user=%s: %s",
                oid,
                root,
                parent,
                sender_mid,
                clean_text,
            )
            return BiliSendResult(
                True,
                "dry_run",
                normalize_external_message_id(900_000_000 + len(self.dry_run_records)),
            )

        low, high = self._send_delay_range
        if high > 0:
            await asyncio.sleep(random.uniform(low, high) if high > low else low)

        try:
            res = await self.client.post_comment(
                oid=oid,
                message=clean_text,
                root=root,
                parent=parent,
            )
        except Exception as exc:
            logger.warning("B 站发评网络异常 (oid=%d, error=%s)", oid, type(exc).__name__)
            return BiliSendResult(False, "network_error")
        if res.ok:
            self.circuit_breaker.record_success()
            self.rate_limiter.record(
                user_id=sender_mid,
                target_id=str(oid),
                thread_id=str(root) if root > 0 else "",
            )
            if reply_message_id is not None:
                self._pending_reply_meta.pop(normalized_reply_id or "", None)
                self._pending_public_tokens.pop(normalized_reply_id or "", None)
            self._pending_public_tokens.pop(token, None)
            self._register_reply_thread(
                meta=meta,
                oid=oid,
                root_rpid=root,
                bot_rpid=int(res.rpid or 0),
            )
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
            return BiliSendResult(True, "sent", normalize_external_message_id(res.rpid or 1))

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
        if res.http_status == 412:
            return BiliSendResult(False, "http_412")
        if res.http_status >= 500 or res.code == 599:
            return BiliSendResult(False, "network_error")
        return BiliSendResult(False, "rejected")

    def _register_reply_thread(
        self,
        *,
        meta: dict[str, Any],
        oid: int,
        root_rpid: int,
        bot_rpid: int,
    ) -> None:
        """登记用户首次 @ 后生成的机器人回复，使后续楼中楼可继续对话。"""
        if bot_rpid <= 0:
            return
        cache_key = str(meta.get("cache_key") or "").strip()
        if not cache_key:
            cache_key = f"video:{BILI_SOURCE_PLATFORM}:{meta.get('bvid', '')}" if meta.get("bvid") else ""
        if not cache_key:
            cache_key = f"bili:oid:{oid}"
        ref = self.thread_store.register(
            oid=oid,
            bot_rpid=bot_rpid,
            root_rpid=root_rpid,
            parent_rpid=bot_rpid,
            cache_key=cache_key,
        )
        if ref is None:
            logger.warning("B 站回复成功但线程归属无法落盘 oid=%d rpid=%d", oid, bot_rpid)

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
        if self._closed:
            return
        self._closed = True
        self._stop_event.set()
        async with self._send_lock:
            await self.client.aclose()
        self.thread_store.close()
