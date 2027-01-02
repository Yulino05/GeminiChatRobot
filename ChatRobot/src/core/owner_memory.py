"""主人全局深层记忆同步服务：从主人私聊自动提炼事实胶囊，并按隐私分级安全同步至各群聊。"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

from core.config import Settings
from core.identifiers import (
    SessionId,
    UserId,
    make_dm_session_id_for_user,
    normalize_session_id,
    normalize_user_id,
)
from core.llm import ModelGateway
from core.memory import MemoryStore
from core.pacing import format_current_time

logger = logging.getLogger(__name__)

# === 主人深层记忆分类、触发词、隐私兜底与日期解析常数 ===
# 允许入库的主人深层记忆标准分类集合
_VALID_CATEGORIES: set[str] = {"纪念日", "偏好", "近况", "约定"}
# 命中高价值关键词时，私聊后立即延迟后台提炼（无需等到周期阈值）
_IMMEDIATE_MEMORY_CUES: tuple[str, ...] = (
    "生日",
    "纪念日",
    "周年",
    "记住",
    "别忘了",
    "我喜欢",
    "我讨厌",
    "我不吃",
    "我爱吃",
    "我叫",
    "喊我",
    "叫我",
    "出差",
    "生病",
    "感冒",
    "发烧",
    "考试",
    "放假",
    "旅游",
    "搬家",
)
# 主人明确要求保密时的兜底拦截词（强制标记为仅限私聊）
_SECRET_GUARD_CUES: tuple[str, ...] = (
    "保密",
    "别告诉",
    "不要告诉",
    "别在群里说",
    "别往群里说",
    "仅私聊",
    "私密",
)
# 用于判定相对日期（如「今天/明天」）是否对应纪念日条目的关键词
_ANNIVERSARY_CUES: tuple[str, ...] = ("生日", "纪念日", "周年")
_ANNIVERSARY_NEAR_DAYS: int = 2
# 匹配中文月日表达（如 `12月23日`、`5月1号`）的正则表达式
_CN_DATE_RE = re.compile(r"(?<!\d)(1[0-2]|0?[1-9])\s*月\s*(3[01]|[12]\d|0?[1-9])\s*[日号]?")
# 匹配数字月日表达（如 `12-23`、`12/23`）的正则表达式
_NUM_DATE_RE = re.compile(r"(?<!\d)(1[0-2]|0?[1-9])[-/](3[01]|[12]\d|0?[1-9])(?!\d)")
# 命中高价值词后等待短连发私聊落库的延迟秒数
_IMMEDIATE_SYNC_DELAY_SECONDS: float = 1.8
# 短期近况类记忆允许设置的最大有效天数上限
_MAX_MEMORY_TTL_DAYS: int = 365
# 单日换算秒数常数（24 * 3600）
_SECONDS_PER_DAY: int = 86400


def normalize_mmdd(raw: str) -> str:
    """将日期字符串规整为 MM-DD；无效则返回空字符串。"""
    text = (raw or "").strip()
    if not text:
        return ""
    for pattern in (_CN_DATE_RE, _NUM_DATE_RE):
        m = pattern.search(text)
        if m:
            month, day = int(m.group(1)), int(m.group(2))
            if 1 <= month <= 12 and 1 <= day <= 31:
                return f"{month:02d}-{day:02d}"
    return ""


def extract_mmdd_from_text(text: str, now_ts: int | None = None) -> str:
    """从自然语言文本中提取月-日（MM-DD）；支持显式日期及「今天是我生日」等相对日期。"""
    clean = (text or "").strip()
    if not clean:
        return ""

    explicit = normalize_mmdd(clean)
    if explicit:
        return explicit

    if any(cue in clean for cue in _ANNIVERSARY_CUES):
        now_dt = datetime.fromtimestamp(now_ts if now_ts is not None else time.time())
        if "今天" in clean or "今日" in clean:
            return now_dt.strftime("%m-%d")
        if "明天" in clean or "明日" in clean:
            return (now_dt + timedelta(days=1)).strftime("%m-%d")
        if "后天" in clean:
            return (now_dt + timedelta(days=2)).strftime("%m-%d")
        if "昨天" in clean or "昨日" in clean:
            return (now_dt - timedelta(days=1)).strftime("%m-%d")

    return ""


def infer_owner_memory_category(text: str, event_mmdd: str = "") -> str:
    """为手动录入的主人记忆自动推断分类。"""
    clean = (text or "").strip()
    if event_mmdd or any(cue in clean for cue in _ANNIVERSARY_CUES):
        return "纪念日"
    if any(cue in clean for cue in ("记住", "别忘了", "以后", "约定", "喊我", "叫我")):
        return "约定"
    if any(
        cue in clean
        for cue in ("生病", "感冒", "发烧", "出差", "考试", "放假", "旅游", "搬家", "最近", "这周")
    ):
        return "近况"
    return "偏好"


def _anniversary_distance_days(now_ts: int, event_mmdd: str) -> int | None:
    """返回纪念日距当前日期的最近天数，兼容跨年边界。"""
    try:
        month, day = (int(part) for part in str(event_mmdd).split("-", 1))
        now_date = datetime.fromtimestamp(now_ts).date()
        candidates = [
            datetime(year, month, day).date()
            for year in (now_date.year - 1, now_date.year, now_date.year + 1)
        ]
    except (TypeError, ValueError):
        return None
    return min(abs((candidate - now_date).days) for candidate in candidates)


class OwnerMemoryService:
    """管理主人私聊深层记忆的自动提炼与跨群安全按需注入。"""

    def __init__(
        self,
        *,
        cfg: Settings,
        memory: MemoryStore,
        llm: ModelGateway,
        spawn_task: Callable[[Any], Any],
    ) -> None:
        self.cfg = cfg
        self.memory = memory
        self.llm = llm
        self._spawn_task = spawn_task
        self._running_owners: set[UserId] = set()
        self._scheduled_delayed: set[UserId] = set()

    def maybe_schedule_from_private(
        self,
        session_id: SessionId | int,
        owner_id: UserId | int,
        latest_text: str,
    ) -> None:
        """主人私聊发言后检查是否需要立即或按周期提炼全局深层记忆。"""
        if not self.cfg.enable_owner_memory:
            return
        sid = normalize_session_id(session_id)
        oid = normalize_user_id(owner_id)
        if oid not in self.cfg.owner_users or sid != make_dm_session_id_for_user(oid):
            return
        if oid in self._running_owners:
            return

        clean = (latest_text or "").strip()
        if clean and any(cue in clean for cue in _IMMEDIATE_MEMORY_CUES):
            if oid not in self._scheduled_delayed:
                self._scheduled_delayed.add(oid)
                self._spawn_task(self._delayed_sync(sid, oid, delay=_IMMEDIATE_SYNC_DELAY_SECONDS))
            return

        last_id = self.memory.get_last_owner_mem_msg_id(sid)
        pending_cnt = self.memory.count_user_messages_after(sid, last_id)
        if pending_cnt >= self.cfg.owner_memory_sync_interval:
            self._spawn_task(self.sync_from_private(sid, oid, manual=False))

    async def _delayed_sync(
        self, session_id: SessionId, owner_id: UserId, delay: float = 1.8
    ) -> None:
        try:
            await asyncio.sleep(delay)
            await self.sync_from_private(session_id, owner_id, manual=False)
        finally:
            self._scheduled_delayed.discard(owner_id)

    async def sync_from_private(
        self,
        session_id: SessionId | int,
        owner_id: UserId | int,
        *,
        manual: bool = False,
    ) -> tuple[int, int]:
        """扫描主人私聊新消息并提炼为结构化深层记忆，返回 (写入条数, 扫描的主人消息数)。"""
        sid = normalize_session_id(session_id)
        oid = normalize_user_id(owner_id)
        if oid in self._running_owners:
            return (0, 0)
        self._running_owners.add(oid)
        try:
            last_id = self.memory.get_last_owner_mem_msg_id(sid)
            messages = self.memory.get_messages_after_id(sid, last_id, limit=40)
            if not messages and manual:
                messages = self.memory.get_recent_messages(sid, limit=20)
            if not messages:
                return (0, 0)

            user_msgs = [m for m in messages if m.role == "user"]
            if not user_msgs:
                self.memory.set_last_owner_mem_msg_id(sid, max(m.id for m in messages))
                return (0, 0)

            existing = self.memory.get_owner_memories([oid], for_group=False, limit=30)
            extracted = await self.llm.extract_owner_memories(
                messages=messages,
                existing_memories=existing,
                current_time_str=format_current_time(),
                session_id=sid,
            )
            if extracted is None:
                logger.warning("主人深层记忆提炼失败，保留待处理消息水位线 (session=%s)", sid)
                return (0, 0)

            # 若本批私聊中主人出现任何保密/私密提示词，整批提取结果一律强制标记为仅限私聊（fail-closed）
            batch_has_secret_cue = any(
                any(cue in (m.content or "") for cue in _SECRET_GUARD_CUES) for m in user_msgs
            )

            now = int(time.time())
            saved = 0
            for item in extracted:
                content = str(item.get("content", "")).strip()
                if not content:
                    continue
                raw_cat = str(item.get("category", "偏好")).strip()
                category = (
                    raw_cat
                    if raw_cat in _VALID_CATEGORIES
                    else infer_owner_memory_category(content)
                )
                event_mmdd = normalize_mmdd(str(item.get("event_mmdd", "")))
                if not event_mmdd and category == "纪念日":
                    event_mmdd = extract_mmdd_from_text(content, now_ts=now)

                # 默认私密（False）：仅当模型显式返回 True/true/1/yes 且无保密触发词时才允许跨群共享
                raw_share = item.get("share_in_group", False)
                if isinstance(raw_share, bool):
                    share_in_group = raw_share
                elif isinstance(raw_share, (int, float)):
                    share_in_group = raw_share == 1
                elif isinstance(raw_share, str):
                    share_in_group = raw_share.strip().lower() in {"true", "1", "yes"}
                else:
                    share_in_group = False

                if batch_has_secret_cue or any(cue in content for cue in _SECRET_GUARD_CUES):
                    share_in_group = False

                expires_at: int | None = None
                ttl_days = item.get("ttl_days")
                if ttl_days is not None and ttl_days != "":
                    try:
                        days = int(ttl_days)
                        if days > 0:
                            expires_at = now + min(days, _MAX_MEMORY_TTL_DAYS) * _SECONDS_PER_DAY
                    except (TypeError, ValueError):
                        expires_at = None

                mem_id = self.memory.upsert_owner_memory(
                    owner_id=oid,
                    category=category,
                    content=content,
                    share_in_group=share_in_group,
                    event_mmdd=event_mmdd,
                    expires_at=expires_at,
                )
                if mem_id > 0:
                    saved += 1

            self.memory.set_last_owner_mem_msg_id(sid, max(m.id for m in messages))
            if saved > 0:
                logger.info(
                    "主人深层记忆同步完成 (owner=%s, 扫描=%d条私聊 -> 写入/更新=%d条记忆)",
                    oid,
                    len(user_msgs),
                    saved,
                )
            return (saved, len(user_msgs))
        finally:
            self._running_owners.discard(oid)

    def build_prompt_context(
        self,
        owner_ids: Sequence[UserId | int],
        *,
        is_private: bool,
        owner_present: bool,
        current_text: str,
        owner_nicknames: Sequence[str] = (),
        now_ts: int | None = None,
    ) -> str:
        """构建按需注入 Prompt 的主人深层记忆区块（群聊仅注入公开条目，且自动高亮今日纪念日）。"""
        if not self.cfg.enable_owner_memory or not owner_ids:
            return ""

        now = int(now_ts if now_ts is not None else time.time())
        memories = self.memory.get_owner_memories(
            owner_ids,
            for_group=(not is_private),
            limit=12,
            now_ts=now,
        )
        if not memories:
            return ""

        today_mmdd = datetime.fromtimestamp(now).strftime("%m-%d")
        anniversary_near: dict[int, bool] = {}
        for memory in memories:
            distance = (
                _anniversary_distance_days(now, memory.event_mmdd) if memory.event_mmdd else None
            )
            anniversary_near[id(memory)] = (
                distance is not None and distance <= _ANNIVERSARY_NEAR_DAYS
            )
        has_today_anniversary = any(m.event_mmdd == today_mmdd for m in memories)

        if not is_private:
            mentioned_owner = ("主人" in current_text) or any(
                nick and nick in current_text for nick in owner_nicknames
            )
            anniversary_related = any(cue in (current_text or "") for cue in _ANNIVERSARY_CUES)
            slim_prompt = str(getattr(self.cfg, "prompt_profile", "slim")).lower() == "slim"
            if slim_prompt:
                memories = [
                    m
                    for m in memories
                    if not m.event_mmdd or anniversary_near.get(id(m), False) or anniversary_related
                ]
                if not memories:
                    return ""
                has_today_anniversary = any(m.event_mmdd == today_mmdd for m in memories)
            if not (
                owner_present or has_today_anniversary or mentioned_owner or anniversary_related
            ):
                return ""

        lines: list[str] = []
        for m in memories:
            badges: list[str] = []
            if m.event_mmdd and m.event_mmdd == today_mmdd:
                badges.append("★今天正好是这一天！")
            elif m.event_mmdd:
                badges.append(f"日期:{m.event_mmdd}")
            if is_private and not m.share_in_group:
                badges.append("仅私聊/勿外传")
            suffix = f"（{' | '.join(badges)}）" if badges else ""
            lines.append(f"- [{m.category}] {m.content}{suffix}")

        if is_private:
            title = "【你牢记的主人深层记忆（来自私聊长期同步，标记「仅私聊」的绝不可在群聊提及）】"
        else:
            title = "【你牢记的主人跨群深层记忆（来自主人私聊同步的可公开事实；遇到今日纪念日或合适时机可自然提起祝福，不要生硬背诵）】"
        return f"{title}\n" + "\n".join(lines)
