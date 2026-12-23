"""及其猫 v0.1 主程序：手写 OneBot v11 WebSocket 客户端对接 NapCatQQ。"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import inspect
import json
import logging
from logging.handlers import TimedRotatingFileHandler
import os
import random
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Sequence

import httpx
import websockets

from actions import (
    ActionContext,
    ActionRegistry,
    KeywordStickerAction,
    RepeatPlusOneAction,
)
from commands import CommandContext, CommandHandler
from config import Settings, settings
from content_assets import CatchphraseManager, MemeManager, StickerManager, extract_sticker_tag
from context_attention import ContextAttentionEngine
from knowledge import KnowledgeBase
from llm import GeminiLLM
from memory import MemoryStore
from onebot_parser import (
    ParsedGroupMessage,
    download_and_prepare_images,
    encode_file_to_base64,
    parse_group_message_event,
    parse_private_message_event,
    parse_segments,
)
from profile_growth import ProfileGrowthService
from tools import (
    DynamicInterjectionTracker,
    GroupCooldown,
    MessageDebouncer,
    compute_bubble_typing_delay,
    is_pass_reply,
    should_trigger_reply,
    split_human_bubbles,
)


def _setup_logging(logs_dir: Path) -> logging.Logger:
    """配置控制台 + 按天轮转文件日志（保留最近 7 天）。"""
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(fmt)
        root_logger.addHandler(stream_handler)

        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            file_handler = TimedRotatingFileHandler(
                filename=str(logs_dir / "bot.log"),
                when="midnight",
                interval=1,
                backupCount=7,
                encoding="utf-8",
            )
            file_handler.setFormatter(fmt)
            root_logger.addHandler(file_handler)
        except OSError as exc:
            stream_handler.stream.write(f"初始化文件日志失败，将仅输出到控制台: {exc}\n")

        root_logger.setLevel(logging.INFO)
    return logging.getLogger("jiqimiao")


logger = _setup_logging(settings.logs_dir)


class SingleInstanceLock:
    """进程单实例文件锁：严防误开两个机器人实例同时连接 NapCat 导致每条消息重复回复。"""

    def __init__(self, lock_path: Path, pid_path: Path) -> None:
        self.lock_path = lock_path
        self.pid_path = pid_path
        self._fp: Any = None

    def read_existing_pid(self) -> str:
        try:
            return self.pid_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = open(self.lock_path, "a+b")
        try:
            fp.seek(0)
            if os.name == "nt":
                import msvcrt

                if fp.read(1) == b"":
                    fp.write(b"0")
                    fp.flush()
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fp.close()
            return False

        self._fp = fp
        try:
            self.pid_path.write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass
        return True

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            self._fp.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None
        try:
            if self.pid_path.is_file() and self.read_existing_pid() == str(os.getpid()):
                self.pid_path.unlink()
        except OSError:
            pass


@dataclass
class _PendingMessageItem:
    session_id: int
    target_id: int
    is_private: bool
    user_id: int
    self_id: int
    message_id: int | None
    nickname: str
    display_content: str
    image_urls: list[str]
    reply_message_id: int | None
    row_id: int
    is_direct: bool
    received_at: float
    is_followup: bool = False
    at_user_ids: list[int] = field(default_factory=list)


class NapCatBot:
    def __init__(self, cfg: Settings) -> None:
        self.cfg = cfg
        self.memory = MemoryStore(cfg.db_path)
        self.llm = GeminiLLM(cfg)
        self.cooldown = GroupCooldown(
            normal_seconds=cfg.group_cooldown_seconds,
            at_seconds=cfg.at_cooldown_seconds,
            per_group_seconds=cfg.group_cooldowns,
        )
        self.interjection = DynamicInterjectionTracker()
        self.attention = ContextAttentionEngine()
        self.stickers = StickerManager(cfg.stickers_dir)
        self.actions = ActionRegistry()
        self.actions.register(
            KeywordStickerAction(
                rules_path=cfg.keyword_stickers_path,
                stickers=self.stickers,
            )
        )
        self.actions.register(RepeatPlusOneAction())
        self.catchphrases = CatchphraseManager(cfg.catchphrases_path)
        self.memes = MemeManager(cfg.memes_path)
        self.kb = KnowledgeBase(
            knowledge_dir=cfg.knowledge_dir,
            db_path=cfg.knowledge_db_path,
            embed_fn=self.llm.embed_texts,
        )
        self._kb_synced_on_boot: bool = False
        self.debouncer: MessageDebouncer[_PendingMessageItem] = MessageDebouncer(
            on_flush=self._flush_burst,
            get_delay=lambda: self.cfg.message_debounce_seconds,
            max_items=5,
        )
        self.http_client = httpx.AsyncClient(
            headers={"User-Agent": "JiqimiaoBot/0.1"},
            timeout=15.0,
        )

        self._ws: Any = None
        self._pending_echoes: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._seen_unallowed_groups: set[int] = set()
        self._seen_unallowed_users: set[int] = set()
        self._muted_sessions: set[int] = set()
        self._session_locks: dict[int, asyncio.Lock] = {}
        self._bot_sent_msg_ids: deque[int] = deque(maxlen=500)
        self._seen_event_msg_queue: deque[tuple[int, int]] = deque(maxlen=1000)
        self._seen_event_msg_set: set[tuple[int, int]] = set()
        self._reply_count: int = 0
        self._cache_hit_count: int = 0

        self.growth = ProfileGrowthService(
            cfg=cfg,
            memory=self.memory,
            llm=self.llm,
            spawn_task=self._spawn_task,
        )
        self.commands = CommandHandler(
            cfg=cfg,
            memory=self.memory,
            llm=self.llm,
            kb=self.kb,
            stickers=self.stickers,
            catchphrases=self.catchphrases,
            memes=self.memes,
            interjection=self.interjection,
            debouncer=self.debouncer,
            actions=self.actions,
            growth=self.growth,
            muted_sessions=self._muted_sessions,
            send_text=self._send_text,
            get_runtime_stats=lambda: (self._reply_count, self._cache_hit_count),
            on_reply_increment=self._inc_reply_count,
        )

    def _inc_reply_count(self) -> None:
        self._reply_count += 1

    def _is_duplicate_event_message(self, session_id: int, message_id: int | None) -> bool:
        """按 (session_id, message_id) 去重，防止 NapCat 重连或重复推送导致同一条消息被回复多次。"""
        if message_id is None:
            return False
        key = (session_id, message_id)
        if key in self._seen_event_msg_set:
            logger.debug("跳过重复推送的消息 event (session=%d, msg_id=%d)", session_id, message_id)
            return True
        if len(self._seen_event_msg_queue) == self._seen_event_msg_queue.maxlen:
            oldest = self._seen_event_msg_queue.popleft()
            self._seen_event_msg_set.discard(oldest)
        self._seen_event_msg_queue.append(key)
        self._seen_event_msg_set.add(key)
        return False

    def _get_session_lock(self, session_id: int) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def _spawn_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.exception("后台任务异常: %s", exc)

    def _build_ws_connect_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "ping_interval": 20,
            "ping_timeout": 20,
            "max_size": 16 * 1024 * 1024,
        }
        if self.cfg.napcat_access_token:
            headers = {"Authorization": f"Bearer {self.cfg.napcat_access_token}"}
            sig_params = inspect.signature(websockets.connect).parameters
            if "additional_headers" in sig_params:
                kwargs["additional_headers"] = headers
            elif "extra_headers" in sig_params:
                kwargs["extra_headers"] = headers
        return kwargs

    async def call_api(
        self,
        action: str,
        params: dict[str, Any],
        timeout: float = 15.0,
    ) -> dict[str, Any] | None:
        """通过 OneBot v11 WebSocket 调用 NapCat API 并等待回执。"""
        if self._ws is None:
            logger.warning("WebSocket 未连接，无法调用 API: %s", action)
            return None

        echo = uuid.uuid4().hex
        payload = {"action": action, "params": params, "echo": echo}
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_echoes[echo] = future

        try:
            await self._ws.send(json.dumps(payload, ensure_ascii=False))
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("调用 NapCat API 超时: %s", action)
            return None
        except Exception as exc:
            logger.warning("调用 NapCat API 失败 (%s): %s", action, exc)
            return None
        finally:
            self._pending_echoes.pop(echo, None)

    async def _send_text(
        self,
        *,
        target_id: int,
        text: str,
        is_private: bool,
        reply_message_id: int | None = None,
    ) -> int | None:
        """统一发送群聊/私聊文本消息（可选引用原消息）。"""
        segments: list[dict[str, Any]] = []
        if reply_message_id is not None:
            segments.append({"type": "reply", "data": {"id": str(reply_message_id)}})
        segments.append({"type": "text", "data": {"text": text}})

        action = "send_private_msg" if is_private else "send_group_msg"
        id_key = "user_id" if is_private else "group_id"
        resp = await self.call_api(action, {id_key: target_id, "message": segments})
        if resp and resp.get("status") == "ok":
            data = resp.get("data") or {}
            msg_id = data.get("message_id")
            if msg_id is not None:
                mid = int(msg_id)
                self._bot_sent_msg_ids.append(mid)
                return mid
            return None
        logger.warning("发送%s消息失败 (%s=%s): %s", "私聊" if is_private else "群", id_key, target_id, resp)
        return None

    async def _send_image(
        self,
        *,
        target_id: int,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[int] = (),
    ) -> int | None:
        """统一向群聊/私聊发送一张本地表情包/图片（Base64 编码，群聊可选附带 @群友）。"""
        try:
            b64 = await asyncio.to_thread(encode_file_to_base64, image_path)
        except OSError as exc:
            logger.warning("读取表情包失败 (%s): %s", image_path, exc)
            return None

        segments: list[dict[str, Any]] = []
        if not is_private and at_user_ids:
            for uid in at_user_ids:
                segments.append({"type": "at", "data": {"qq": str(uid)}})
            segments.append({"type": "text", "data": {"text": " "}})
        segments.append({"type": "image", "data": {"file": f"base64://{b64}"}})

        action = "send_private_msg" if is_private else "send_group_msg"
        id_key = "user_id" if is_private else "group_id"
        resp = await self.call_api(
            action,
            {
                id_key: target_id,
                "message": segments,
            },
        )
        if resp and resp.get("status") == "ok":
            data = resp.get("data") or {}
            msg_id = data.get("message_id")
            if msg_id is not None:
                mid = int(msg_id)
                self._bot_sent_msg_ids.append(mid)
                return mid
            return None
        logger.warning(
            "发送%s表情包失败 (%s=%s, file=%s): %s",
            "私聊" if is_private else "群",
            id_key,
            target_id,
            image_path.name,
            resp,
        )
        return None

    def _roll_available_stickers(self, session_id: int) -> list[str]:
        """按概率决定本次回复是否允许配发表情包，并返回打乱且排除近期重复后的标签列表。"""
        prob = self.cfg.sticker_reply_probability
        if prob <= 0 or random.random() >= prob:
            return []
        return self.stickers.get_shuffled_candidates(session_id)

    async def _resolve_quoted_message(
        self,
        session_id: int,
        reply_message_id: int | None,
        self_id: int,
    ) -> tuple[str, list[str]]:
        """解析被引用消息的文本和图片链接（先查本地库，未命中再查 NapCat get_msg）。"""
        if reply_message_id is None:
            return "", []

        stored = self.memory.get_message_by_onebot_id(session_id, reply_message_id)
        if stored is not None:
            quote_text = f"{stored.nickname}: {stored.content}"
            return quote_text, list(stored.image_urls)

        resp = await self.call_api("get_msg", {"message_id": reply_message_id})
        if not resp or resp.get("status") != "ok":
            return "", []

        data = resp.get("data") or {}
        sender = data.get("sender") or {}
        q_nick = str(sender.get("card") or sender.get("nickname") or "对方")
        _, q_display, q_imgs, _, _, _ = parse_segments(
            data.get("message"),
            self_id=self_id,
            raw_message=str(data.get("raw_message", "")),
        )
        return (f"{q_nick}: {q_display}" if q_display else ""), q_imgs

    async def _caption_message_background(
        self,
        row_id: int,
        image_urls: list[str],
    ) -> None:
        """后台识图（带 SHA256 哈希缓存，高频表情包只识别一次、后续 0 Token 命中）。"""
        images = await download_and_prepare_images(
            image_urls,
            self.http_client,
            max_count=2,
        )
        if not images:
            return

        captions: list[str] = []
        for img in images:
            cached = self.memory.get_image_caption_cache(img.sha256)
            if cached:
                self._cache_hit_count += 1
                captions.append(cached)
                logger.debug("命中表情包哈希缓存 (sha256=%s): %s", img.sha256[:8], cached)
                continue

            desc = await self.llm.describe_images([img])
            if desc:
                self.memory.save_image_caption_cache(img.sha256, desc)
                captions.append(desc)

        if captions:
            merged = "；".join(captions)
            self.memory.update_image_caption(row_id, merged)
            logger.debug("已写入图片描述 (row_id=%d): %s", row_id, merged)

    def _sync_reloaded_config(self) -> None:
        """将热重载后的 .env 配置同步到运行中组件。"""
        self.cooldown.normal_seconds = self.cfg.group_cooldown_seconds
        self.cooldown.at_seconds = self.cfg.at_cooldown_seconds
        self.cooldown.per_group_seconds = dict(self.cfg.group_cooldowns)
        self._seen_unallowed_groups.clear()
        self._seen_unallowed_users.clear()

    async def _wait_reply_delay(
        self,
        started_at: float,
        *,
        is_followup: bool = False,
    ) -> None:
        """拟人回复延迟（自动扣除合并等待与模型思考耗时；热聊追问态自动切为快节奏）。"""
        cfg_low, cfg_high = self.cfg.reply_delay_range
        if cfg_high <= 0:
            return
        if is_followup:
            fu_low, fu_high = self.cfg.followup_delay_range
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

    def _is_reply_to_bot(
        self,
        session_id: int,
        reply_message_id: int | None,
        self_id: int,
    ) -> bool:
        """判断当前消息是否直接引用回复了机器人发过的任意气泡或表情包。"""
        if reply_message_id is None:
            return False
        if reply_message_id in self._bot_sent_msg_ids:
            return True
        stored = self.memory.get_message_by_onebot_id(session_id, reply_message_id)
        if stored is not None and (stored.role == "assistant" or stored.user_id == self_id):
            return True
        return False

    def _effective_debounce_delay(self, is_followup: bool) -> float:
        """计算当前会话本次入队的合并窗口：热聊追问态自动缩短，避免追问傻等。"""
        normal = self.cfg.message_debounce_seconds
        if not is_followup:
            return normal
        return min(normal, self.cfg.followup_debounce_seconds)

    def _is_owner(self, user_id: int) -> bool:
        return user_id in self.cfg.owner_users

    def _is_admin(self, user_id: int) -> bool:
        return user_id in self.cfg.admin_users or user_id in self.cfg.owner_users

    def _enrich_at_mentions(self, group_id: int, content: str, at_user_ids: list[int]) -> str:
        """将消息中的 @QQ号 翻译为 @昵称(QQ:xxx)（仅查当前群档案，不跨群）。"""
        if not content or not at_user_ids:
            return content
        known = self.memory.get_known_nicknames(group_id, at_user_ids)
        enriched = content
        for uid, nick in known.items():
            enriched = enriched.replace(f"@{uid}", f"@{nick}(QQ:{uid})")
        return enriched

    def _build_speaker_cards(self, session_id: int, items: list[_PendingMessageItem]) -> str:
        """为本次触发消息的说话人构建显式身份卡：昵称 + QQ号 + 身份 + 本会话备注。"""
        lines: list[str] = []
        seen_uids: set[int] = set()
        for it in items:
            if it.user_id in seen_uids:
                continue
            seen_uids.add(it.user_id)
            profile = self.memory.get_user_profile(session_id, it.user_id)
            traits = profile.traits if (profile and profile.traits) else "暂无"
            memo = profile.memo if (profile and profile.memo) else "暂无"
            if self._is_owner(it.user_id):
                role_label = "主人"
            elif self._is_admin(it.user_id):
                role_label = "管理员"
            else:
                role_label = "好友" if it.is_private else "群友"
            lines.append(
                f"- 昵称：{it.nickname} | QQ：{it.user_id} | 身份：{role_label} | 性格：{traits} | 备注：{memo}"
            )
        return "\n".join(lines)

    async def handle_group_message(self, event: dict[str, Any]) -> None:
        if self.cfg.reload_if_changed():
            self._sync_reloaded_config()

        parsed = parse_group_message_event(event)
        if parsed.user_id == parsed.self_id:
            return
        if self._is_duplicate_event_message(parsed.group_id, parsed.message_id):
            return

        if parsed.group_id not in self.cfg.allowed_groups:
            if parsed.group_id not in self._seen_unallowed_groups:
                self._seen_unallowed_groups.add(parsed.group_id)
                logger.info(
                    "收到未在白名单中的群消息 group_id=%d (发送者: %s)，如需启用请将该群号加入 .env 的 ALLOWED_GROUPS",
                    parsed.group_id,
                    parsed.nickname,
                )
            return

        if not parsed.display_content and not parsed.image_urls:
            return

        self.memory.upsert_user_profile(
            group_id=parsed.group_id,
            user_id=parsed.user_id,
            nickname=parsed.nickname,
            memo=None,
        )
        if parsed.at_user_ids:
            parsed.display_content = self._enrich_at_mentions(
                parsed.group_id,
                parsed.display_content,
                parsed.at_user_ids,
            )

        # 指令优先处理，不写入聊天流水
        if await self.commands.handle(
            CommandContext(
                session_id=parsed.group_id,
                target_id=parsed.group_id,
                user_id=parsed.user_id,
                self_id=parsed.self_id,
                message_id=parsed.message_id,
                nickname=parsed.nickname,
                text=parsed.text,
                at_user_ids=parsed.at_user_ids,
                is_private=False,
                is_at_bot=parsed.is_at_bot,
            )
        ):
            return

        row_id = self.memory.save_message(
            group_id=parsed.group_id,
            message_id=parsed.message_id,
            user_id=parsed.user_id,
            nickname=parsed.nickname,
            role="user",
            content=parsed.display_content or "[图片/表情包]",
            image_urls=parsed.image_urls,
            created_at=parsed.created_at,
        )

        if self.cfg.auto_caption_images and parsed.image_urls:
            self._spawn_task(self._caption_message_background(row_id, parsed.image_urls))

        self.growth.maybe_schedule(parsed.group_id)

        if parsed.group_id in self._muted_sessions:
            return

        # 本地 0 Token 检查是否命中标记了「触发」的热梗词（如「及其及其」）或引用回复机器人
        session_memes = self.memory.get_session_memes(parsed.group_id)
        _, meme_auto_trigger = self.memes.match_text(parsed.text, session_memes=session_memes)
        called_by_name = any(alias and alias in parsed.text for alias in self.cfg.bot_aliases)
        is_reply_to_bot = self._is_reply_to_bot(
            parsed.group_id, parsed.reply_message_id, parsed.self_id
        )
        is_direct_signal = parsed.is_at_bot or called_by_name or meme_auto_trigger or is_reply_to_bot
        is_followup = self.interjection.is_in_active_window(
            parsed.group_id, self.cfg.active_chat_window_seconds
        )
        debounce_delay = self._effective_debounce_delay(is_followup or is_reply_to_bot)
        has_pending = self.debouncer.has_pending(parsed.group_id)

        # 轻量本地互动工具分发（例如群聊 +1 复读队形；自然语言点名互动交由 Gemini Function Calling 处理）
        action_ctx = self._build_action_context(
            session_id=parsed.group_id,
            target_id=parsed.group_id,
            user_id=parsed.user_id,
            self_id=parsed.self_id,
            text=parsed.text,
            is_private=False,
            at_user_ids=parsed.at_user_ids,
            is_at_bot=parsed.is_at_bot,
            has_images=bool(parsed.image_urls),
            has_pending_burst=has_pending,
            is_direct_signal=is_direct_signal,
        )
        if self.actions.dispatch(action_ctx):
            return

        # 若当前群已有连发缓冲：仅吸收「同一触发者的连发」或「其他直接呼叫机器人的消息」，避免无关路人打断或拖延回复
        if has_pending:
            pending_items = self.debouncer.peek_items(parsed.group_id)
            pending_users = {it.user_id for it in pending_items}
            if parsed.user_id in pending_users or is_direct_signal:
                self.debouncer.push(
                    parsed.group_id,
                    self._make_pending_group_item(
                        parsed, row_id, is_direct_signal, is_followup=is_followup or is_reply_to_bot
                    ),
                    delay_override=debounce_delay,
                )
            return

        if meme_auto_trigger:
            trigger = self.cooldown.can_reply(parsed.group_id, is_direct=True)
            is_direct = True
            interject_mode = "热梗触发"
        else:
            eff_prob, cd_scale, interject_mode = self.interjection.compute_effective_probability(
                group_id=parsed.group_id,
                base_probability=self.cfg.get_reply_probability(parsed.group_id),
                is_owner=self._is_owner(parsed.user_id),
                idle_multiplier=self.cfg.idle_reply_multiplier,
                owner_multiplier=self.cfg.owner_reply_multiplier,
                streak_multiplier=self.cfg.streak_reply_multiplier,
                active_window=self.cfg.active_chat_window_seconds,
                max_ambient_streak=self.cfg.max_consecutive_ambient_replies,
            )
            trigger, is_direct = should_trigger_reply(
                parsed=parsed,
                bot_aliases=self.cfg.bot_aliases,
                random_probability=eff_prob,
                cooldown=self.cooldown,
                cooldown_scale=cd_scale,
                is_reply_to_bot=is_reply_to_bot,
            )
        if not trigger:
            return
        if not is_direct:
            logger.debug(
                "[群 %d] 动态插话命中 (%s, 有效概率=%.0f%%)",
                parsed.group_id,
                interject_mode,
                eff_prob * 100,
            )

        self.debouncer.push(
            parsed.group_id,
            self._make_pending_group_item(
                parsed, row_id, is_direct, is_followup=is_followup or is_reply_to_bot
            ),
            delay_override=debounce_delay,
        )

    @staticmethod
    def _make_pending_group_item(
        parsed: ParsedGroupMessage,
        row_id: int,
        is_direct: bool,
        is_followup: bool = False,
    ) -> _PendingMessageItem:
        return _PendingMessageItem(
            session_id=parsed.group_id,
            target_id=parsed.group_id,
            is_private=False,
            user_id=parsed.user_id,
            self_id=parsed.self_id,
            message_id=parsed.message_id,
            nickname=parsed.nickname,
            display_content=parsed.display_content,
            image_urls=parsed.image_urls,
            reply_message_id=parsed.reply_message_id,
            row_id=row_id,
            is_direct=is_direct,
            received_at=time.monotonic(),
            is_followup=is_followup,
            at_user_ids=list(parsed.at_user_ids),
        )

    def _record_action_reply_sent(self, session_id: int, is_direct: bool) -> None:
        self.cooldown.mark_replied(session_id)
        self.interjection.record_bot_reply(
            session_id,
            is_direct=is_direct,
            active_window=self.cfg.active_chat_window_seconds,
        )
        self._reply_count += 1
        self.actions.notify_bot_replied(session_id)

    def _save_action_assistant_message(
        self,
        session_id: int,
        msg_id: int | None,
        self_id: int,
        content: str,
    ) -> None:
        self.memory.save_message(
            group_id=session_id,
            message_id=msg_id,
            user_id=self_id,
            nickname=self.cfg.bot_name,
            role="assistant",
            content=content,
        )

    def _build_action_context(
        self,
        *,
        session_id: int,
        target_id: int,
        user_id: int,
        self_id: int,
        text: str,
        is_private: bool,
        at_user_ids: Sequence[int] = (),
        is_at_bot: bool = False,
        has_images: bool = False,
        has_pending_burst: bool = False,
        is_direct_signal: bool = False,
    ) -> ActionContext:
        return ActionContext(
            session_id=session_id,
            target_id=target_id,
            user_id=user_id,
            self_id=self_id,
            text=text,
            is_private=is_private,
            at_user_ids=list(at_user_ids),
            is_at_bot=is_at_bot,
            has_images=has_images,
            has_pending_burst=has_pending_burst,
            is_direct_signal=is_direct_signal,
            command_prefix=self.cfg.command_prefix,
            base_reply_probability=(0.0 if is_private else self.cfg.get_reply_probability(target_id)),
            repeat_plus_one_probability=self.cfg.repeat_plus_one_probability,
            send_text=self._send_text,
            send_image=self._send_image,
            get_session_lock=self._get_session_lock,
            is_muted=lambda sid: sid in self._muted_sessions,
            can_reply=lambda sid, direct: self.cooldown.can_reply(sid, is_direct=direct),
            mark_cooldown=self.cooldown.mark_replied,
            record_reply_sent=self._record_action_reply_sent,
            save_assistant_message=self._save_action_assistant_message,
            resolve_nickname_to_qq=self.memory.find_user_id_by_nickname,
            spawn_task=self._spawn_task,
        )

    async def handle_private_message(self, event: dict[str, Any]) -> None:
        if self.cfg.reload_if_changed():
            self._sync_reloaded_config()

        parsed = parse_private_message_event(event)
        if parsed.user_id == parsed.self_id:
            return
        if self._is_duplicate_event_message(parsed.session_id, parsed.message_id):
            return

        if parsed.user_id not in self.cfg.allowed_private_users:
            if parsed.user_id not in self._seen_unallowed_users:
                self._seen_unallowed_users.add(parsed.user_id)
                logger.info(
                    "收到未在私聊白名单中的消息 user_id=%d (%s)，如需允许私聊请加入 .env 的 ALLOWED_PRIVATE_USERS",
                    parsed.user_id,
                    parsed.nickname,
                )
            return

        if not parsed.display_content and not parsed.image_urls:
            return

        session_id = parsed.session_id
        self.memory.upsert_user_profile(
            group_id=session_id,
            user_id=parsed.user_id,
            nickname=parsed.nickname,
            memo=None,
        )

        # 指令优先处理，不写入聊天流水
        if await self.commands.handle(
            CommandContext(
                session_id=session_id,
                target_id=parsed.user_id,
                user_id=parsed.user_id,
                self_id=parsed.self_id,
                message_id=parsed.message_id,
                nickname=parsed.nickname,
                text=parsed.text,
                at_user_ids=[],
                is_private=True,
            )
        ):
            return

        row_id = self.memory.save_message(
            group_id=session_id,
            message_id=parsed.message_id,
            user_id=parsed.user_id,
            nickname=parsed.nickname,
            role="user",
            content=parsed.display_content or "[图片/表情包]",
            image_urls=parsed.image_urls,
            created_at=parsed.created_at,
        )

        if self.cfg.auto_caption_images and parsed.image_urls:
            self._spawn_task(self._caption_message_background(row_id, parsed.image_urls))

        self.growth.maybe_schedule(session_id)

        if session_id in self._muted_sessions:
            return

        private_action_ctx = self._build_action_context(
            session_id=session_id,
            target_id=parsed.user_id,
            user_id=parsed.user_id,
            self_id=parsed.self_id,
            text=parsed.text,
            is_private=True,
            has_images=bool(parsed.image_urls),
            has_pending_burst=self.debouncer.has_pending(session_id),
            is_direct_signal=True,
        )
        if self.actions.dispatch(private_action_ctx):
            return

        if not self.debouncer.has_pending(session_id) and not self.cooldown.can_reply(
            session_id, is_direct=True
        ):
            return

        is_followup = self.interjection.is_in_active_window(
            session_id, self.cfg.active_chat_window_seconds
        )
        self.debouncer.push(
            session_id,
            _PendingMessageItem(
                session_id=session_id,
                target_id=parsed.user_id,
                is_private=True,
                user_id=parsed.user_id,
                self_id=parsed.self_id,
                message_id=parsed.message_id,
                nickname=parsed.nickname,
                display_content=parsed.display_content,
                image_urls=parsed.image_urls,
                reply_message_id=parsed.reply_message_id,
                row_id=row_id,
                is_direct=True,
                received_at=time.monotonic(),
                is_followup=is_followup,
            ),
            delay_override=self._effective_debounce_delay(is_followup),
        )

    async def _flush_burst(
        self,
        session_id: int,
        items: list[_PendingMessageItem],
    ) -> None:
        """统一执行群聊与私聊的合并消息回复流程。"""
        if not items or session_id in self._muted_sessions:
            return

        last_item = items[-1]
        is_private = last_item.is_private
        target_id = last_item.target_id
        is_direct = True if is_private else any(it.is_direct for it in items)
        is_followup = any(it.is_followup for it in items)
        started_at = last_item.received_at
        burst_row_ids = {it.row_id for it in items}

        unique_senders: list[tuple[int, str]] = []
        seen_sender_uids: set[int] = set()
        for it in items:
            if it.user_id not in seen_sender_uids:
                seen_sender_uids.add(it.user_id)
                unique_senders.append((it.user_id, it.nickname))

        if len(unique_senders) == 1:
            uid, nick = unique_senders[0]
            current_sender = f"{nick}(QQ:{uid})"
            current_content = "\n".join(
                (it.display_content or "[发了一张图片/表情包]") for it in items
            )
        else:
            current_sender = "、".join(f"{nick}(QQ:{uid})" for uid, nick in unique_senders)
            current_content = "\n".join(
                f"{it.nickname}(QQ:{it.user_id}): {it.display_content or '[发了一张图片/表情包]'}"
                for it in items
            )
        speaker_cards = self._build_speaker_cards(session_id, items)

        direct_items = [it for it in items if it.is_direct]
        reply_target_msg_id = (
            direct_items[-1].message_id if direct_items else last_item.message_id
        )

        async with self._get_session_lock(session_id):
            quoted_texts: list[str] = []
            all_image_urls: list[str] = []
            seen_reply_ids: set[int] = set()

            for it in items:
                all_image_urls.extend(it.image_urls)
                rid = it.reply_message_id
                if rid is not None and rid not in seen_reply_ids:
                    seen_reply_ids.add(rid)
                    q_text, q_imgs = await self._resolve_quoted_message(
                        session_id,
                        rid,
                        it.self_id,
                    )
                    if q_text:
                        quoted_texts.append(q_text)
                    all_image_urls.extend(q_imgs)

            quoted_text = "\n".join(quoted_texts)
            prepared_images = await download_and_prepare_images(
                all_image_urls,
                self.http_client,
                max_count=self.cfg.max_images_per_request,
            )

            max_age_sec = (
                int(self.cfg.context_max_age_hours * 3600)
                if self.cfg.context_max_age_hours > 0
                else None
            )
            fetch_limit = (
                max(self.cfg.context_limit * 2, 40)
                if self.cfg.enable_context_attention
                else self.cfg.context_limit
            )
            recent = self.memory.get_recent_messages(
                session_id,
                limit=fetch_limit + len(burst_row_ids),
                max_age_seconds=max_age_sec,
            )
            candidate_history = [m for m in recent if m.id not in burst_row_ids]

            attention_context_block = ""
            if self.cfg.enable_context_attention and candidate_history:
                burst_at_uid_set = {uid for it in items for uid in it.at_user_ids}
                attn_result = self.attention.select(
                    candidates=candidate_history,
                    current_user_ids={it.user_id for it in items},
                    mentioned_user_ids=burst_at_uid_set,
                    quoted_message_ids=seen_reply_ids,
                    owner_user_ids=self.cfg.owner_users,
                    current_text=f"{current_content}\n{quoted_text}".strip(),
                    is_direct=is_direct,
                    is_private=is_private,
                    has_images=bool(prepared_images),
                    max_context_limit=self.cfg.context_limit,
                )
                recent_without_current = attn_result.selected_messages
                attention_context_block = self.attention.format_for_prompt(
                    attn_result,
                    is_private=is_private,
                )
                logger.debug(
                    "[会话 %d] 上下文注意力筛选: 候选=%d -> 焦点=%d / 背景=%d / 裁剪=%d (预算=%d)",
                    session_id,
                    attn_result.total_candidates,
                    len(attn_result.focus_messages),
                    len(attn_result.background_messages),
                    attn_result.dropped_count,
                    attn_result.budget_total,
                )
            else:
                recent_without_current = candidate_history[-self.cfg.context_limit :]

            # 按“当前在场成员”精准注入性格与关系（极大节省 Token）
            active_uids = {it.user_id for it in items} | {
                uid for it in items for uid in it.at_user_ids
            } | {
                m.user_id for m in recent_without_current if m.role == "user"
            }
            profiles = self.memory.get_profiles_for_users(session_id, list(active_uids))
            relations = (
                []
                if is_private
                else self.memory.get_relations_for_users(session_id, list(active_uids), limit=10)
            )

            # 直呼/私聊时，如知识库非空且开启自动检索，按高阈值自动挂载相关星际公民攻略
            knowledge_context = ""
            if (
                is_direct
                and self.cfg.kb_auto_search
                and len(current_content.strip()) >= 4
                and self.kb.get_stats()[1] > 0
            ):
                kb_hits = await self.kb.search(
                    current_content,
                    top_k=3,
                    min_score=self.cfg.kb_min_score,
                )
                if kb_hits:
                    knowledge_context = self.kb.format_chunks_for_prompt(kb_hits)
                    logger.info(
                        "知识库命中 %d 条攻略 (最高分=%.2f): %s",
                        len(kb_hits),
                        kb_hits[0].score,
                        kb_hits[0].source,
                    )

            # 本地 0 Token 扫描当前消息及最近 3 条上下文，仅把命中的热梗/黑话解释按需注入 Prompt
            recent_snippet = "\n".join(m.content for m in recent_without_current[-3:])
            meme_scan_text = f"{current_content}\n{quoted_text}\n{recent_snippet}"
            session_memes = self.memory.get_session_memes(session_id)
            meme_hits, _ = self.memes.match_text(meme_scan_text, session_memes=session_memes)
            meme_context = self.memes.format_matches_for_prompt(meme_hits)

            available_stickers = self._roll_available_stickers(session_id)
            rolled_catchphrase = (
                None
                if knowledge_context
                else self.catchphrases.roll_catchphrase(session_id, self.cfg.catchphrase_probability)
            )
            allow_pass = (
                (not is_private)
                and (not is_direct)
                and (not knowledge_context)
                and self.cfg.allow_ambient_pass
            )
            ai_tool_decls = (
                self.actions.get_ai_tool_declarations()
                if (is_direct and not knowledge_context and self.cfg.enable_ai_action_tools)
                else []
            )
            reply_result = await self.llm.chat_reply_with_tools(
                recent_messages=recent_without_current,
                current_sender=current_sender,
                current_content=current_content,
                speaker_cards=speaker_cards,
                knowledge_context=knowledge_context,
                meme_context=meme_context,
                images=prepared_images,
                quoted_context=quoted_text,
                profiles=profiles,
                relations=relations,
                is_direct=is_direct,
                is_private=is_private,
                allow_pass=allow_pass,
                available_stickers=available_stickers,
                catchphrase_hint=rolled_catchphrase.format_hint() if rolled_catchphrase else "",
                attention_context_block=attention_context_block,
                function_declarations=ai_tool_decls,
            )

            # 执行 Gemini Function Calling 互动工具（如自然语言点名攻击某群友）
            if reply_result.tool_calls:
                await self._wait_reply_delay(started_at, is_followup=is_followup)
                burst_at_uids: list[int] = []
                for it in items:
                    burst_at_uids.extend(it.at_user_ids)
                fallback_comment, _ = extract_sticker_tag(
                    reply_result.text, [], sticker_manager=self.stickers
                )
                tool_ctx = self._build_action_context(
                    session_id=session_id,
                    target_id=target_id,
                    user_id=last_item.user_id,
                    self_id=last_item.self_id,
                    text=current_content,
                    is_private=is_private,
                    at_user_ids=burst_at_uids,
                    is_at_bot=is_direct,
                    has_images=bool(prepared_images),
                    is_direct_signal=is_direct,
                )
                handled_by_tool = False
                for idx, call in enumerate(reply_result.tool_calls):
                    res = await self.actions.execute_ai_tool(
                        call.name,
                        call.args,
                        tool_ctx,
                        fallback_text=(fallback_comment if idx == 0 else ""),
                    )
                    if res.get("ok"):
                        handled_by_tool = True
                if handled_by_tool:
                    return

            raw_reply = reply_result.text
            if allow_pass and is_pass_reply(raw_reply):
                logger.info("[群 %d] 随机插话命中但 AI 判断无需插嘴 ([PASS])，默默潜水", target_id)
                return

            reply_text, sticker_category = extract_sticker_tag(
                raw_reply, available_stickers, sticker_manager=self.stickers
            )
            sticker_path = self.stickers.pick_sticker(sticker_category) if sticker_category else None

            if not reply_text and (sticker_path is None or not sticker_category):
                if not is_direct and not is_private:
                    logger.info("[群 %d] 随机插话解析结果为空，跳过本次回复", target_id)
                    return
                reply_text = "呜喵？"

            bubbles: list[str] = []
            if reply_text:
                if self.cfg.split_reply_bubbles and not knowledge_context:
                    bubbles = split_human_bubbles(
                        reply_text,
                        max_bubbles=self.cfg.max_reply_bubbles,
                        strip_trailing_period=True,
                    )
                else:
                    bubbles = [reply_text]

            await self._wait_reply_delay(started_at, is_followup=is_followup)
            sent_msg_id: int | None = None
            for idx, bubble in enumerate(bubbles):
                if idx > 0:
                    await asyncio.sleep(compute_bubble_typing_delay(bubble))
                msg_id = await self._send_text(
                    target_id=target_id,
                    text=bubble,
                    is_private=is_private,
                    reply_message_id=(
                        reply_target_msg_id if (idx == 0 and not is_private and is_direct) else None
                    ),
                )
                sent_msg_id = sent_msg_id or msg_id

            if sticker_path is not None and sticker_category:
                if bubbles:
                    await asyncio.sleep(random.uniform(0.4, 0.9))
                img_msg_id = await self._send_image(
                    target_id=target_id,
                    image_path=sticker_path,
                    is_private=is_private,
                )
                if img_msg_id is not None:
                    self.stickers.mark_used(session_id, sticker_category)
                sent_msg_id = sent_msg_id or img_msg_id

            self.cooldown.mark_replied(session_id)
            self.interjection.record_bot_reply(
                session_id,
                is_direct=is_direct,
                active_window=self.cfg.active_chat_window_seconds,
            )
            self.actions.notify_bot_replied(session_id)
            self._reply_count += 1

            joined_reply = "\n".join(bubbles)
            log_reply = " / ".join(bubbles) if len(bubbles) > 1 else joined_reply
            if sticker_category and sticker_path is not None:
                log_reply = f"{log_reply} [已发图:{sticker_category}]".strip()
            self.memory.save_message(
                group_id=session_id,
                message_id=sent_msg_id,
                user_id=last_item.self_id,
                nickname=self.cfg.bot_name,
                role="assistant",
                content=joined_reply or "（发了一张表情包）",
            )
            merged_tag = f"合并{len(items)}条/" if len(items) > 1 else ""
            if is_private:
                logger.info(
                    "[私聊 %d] 回复 %s (%s私聊): %s",
                    target_id,
                    current_sender,
                    merged_tag,
                    log_reply.replace("\n", " ")[:80],
                )
            else:
                logger.info(
                    "[群 %d] 回复 %s (%s%s): %s",
                    target_id,
                    current_sender,
                    merged_tag,
                    "直呼" if is_direct else "插话",
                    log_reply.replace("\n", " ")[:80],
                )

    async def _handle_ws_payload(self, raw_message: str) -> None:
        try:
            data = json.loads(raw_message)
        except json.JSONDecodeError:
            logger.warning("收到非 JSON 消息: %s", raw_message[:120])
            return

        echo = data.get("echo")
        if echo and echo in self._pending_echoes:
            future = self._pending_echoes[echo]
            if not future.done():
                future.set_result(data)
            return

        post_type = data.get("post_type")
        if post_type == "meta_event":
            if data.get("meta_event_type") == "lifecycle" and data.get("sub_type") == "connect":
                logger.info("NapCat OneBot v11 握手成功，机器人 QQ=%s", data.get("self_id"))
            return

        if post_type == "message":
            msg_type = data.get("message_type")
            if msg_type == "group":
                self._spawn_task(self.handle_group_message(data))
            elif msg_type == "private":
                self._spawn_task(self.handle_private_message(data))

    async def _sync_kb_on_boot(self) -> None:
        stats = await self.kb.sync_index()
        if stats.total_files > 0 or stats.removed_files > 0:
            logger.info(
                "启动知识库同步完成：文档=%d（更新 %d / 清理 %d），共 %d 条片段",
                stats.total_files,
                stats.updated_files,
                stats.removed_files,
                stats.total_chunks,
            )

    async def run_forever(self) -> None:
        for warn in self.cfg.validate():
            logger.warning(warn)

        if not self._kb_synced_on_boot:
            self._kb_synced_on_boot = True
            self._spawn_task(self._sync_kb_on_boot())

        backoff = 2.0
        connect_kwargs = self._build_ws_connect_kwargs()

        while True:
            try:
                logger.info("正在连接 NapCat WebSocket: %s", self.cfg.napcat_ws_url)
                async with websockets.connect(self.cfg.napcat_ws_url, **connect_kwargs) as ws:
                    self._ws = ws
                    backoff = 2.0
                    logger.info("已连接到 NapCat，%s 上岗啦喵~", self.cfg.bot_name)
                    async for raw in ws:
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8", errors="ignore")
                        await self._handle_ws_payload(raw)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("与 NapCat 的连接断开 (%s)，%.0f 秒后重连...", exc, backoff)
                self._ws = None
                for fut in list(self._pending_echoes.values()):
                    if not fut.done():
                        fut.set_exception(ConnectionError("WebSocket disconnected"))
                self._pending_echoes.clear()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def shutdown(self) -> None:
        await self.debouncer.cancel_all()
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        await self.http_client.aclose()
        self.kb.close()
        self.memory.close()
        logger.info("%s 已安全下班，Memory.db 已保存。", self.cfg.bot_name)


async def main() -> None:
    lock = SingleInstanceLock(
        lock_path=settings.db_path.parent / "bot.lock",
        pid_path=settings.db_path.parent / "bot.pid",
    )
    if not lock.acquire():
        old_pid = lock.read_existing_pid()
        pid_hint = f" (PID={old_pid})" if old_pid else ""
        logger.error(
            "检测到已有另一个 %s 实例正在运行%s！为防止重复回复同一条消息，本次启动已自动退出。"
            "如需重启，请先在旧窗口按 Ctrl+C 安全退出后再重新启动。",
            settings.bot_name,
            pid_hint,
        )
        sys.exit(1)

    bot = NapCatBot(settings)
    try:
        await bot.run_forever()
    finally:
        try:
            await bot.shutdown()
        finally:
            lock.release()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
