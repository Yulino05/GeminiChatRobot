"""全平台共用对话节奏控制工具：冷却、动态插话、字数档位、连发合并、多气泡拆分与 [PASS] 解析。"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from core.content_assets import (
    CatchphraseEntry,
    CatchphraseManager,
    MemeManager,
    MemeMatch,
    MemeRule,
    StickerManager,
    extract_sticker_tag,
)
from core.identifiers import (
    SessionId,
    UserId,
    normalize_session_id,
    normalize_user_id,
)
from core.media import (
    MAX_IMAGE_BYTES,
    MAX_IMAGE_EDGE,
    PreparedImage,
    _process_image_sync,
    download_and_prepare_image,
    download_and_prepare_images,
    encode_file_to_base64,
    format_current_time,
    format_timestamp,
)

# 泛型消息类型变量，用于 MessageDebouncer 缓冲队列类型标注
T = TypeVar("T")

logger = logging.getLogger(__name__)

# 冷却缩放系数下限，防止极高热度下群冷却被缩放到接近 0 导致刷屏
_MIN_COOLDOWN_SCALE: float = 0.2
# 多气泡连发时模拟真人打字停顿的最短等待秒数
_BUBBLE_TYPING_MIN_SECONDS: float = 0.6
# 多气泡连发时模拟真人打字停顿的最长等待秒数
_BUBBLE_TYPING_MAX_SECONDS: float = 2.4
# 情绪味道对拆泡打字停顿的缩放边界（默认 1.0 保持原节奏）
_BUBBLE_DELAY_SCALE_MIN: float = 0.75
_BUBBLE_DELAY_SCALE_MAX: float = 1.35


class GroupCooldown:
    """按会话维护发言冷却，防止刷屏和触发平台风控（支持按群单独覆盖冷却时长）。"""

    def __init__(
        self,
        normal_seconds: float = 5.0,
        at_seconds: float = 1.5,
        per_group_seconds: Mapping[str, float] | Mapping[int, float] | None = None,
    ) -> None:
        self.normal_seconds = normal_seconds
        self.at_seconds = at_seconds
        self.per_group_seconds: dict[SessionId, float] = {
            normalize_session_id(k): float(v) for k, v in (per_group_seconds or {}).items()
        }
        self._last_reply_ts: dict[SessionId, float] = {}

    def _lookup_group_limit(self, sid: SessionId) -> float:
        if sid in self.per_group_seconds:
            return self.per_group_seconds[sid]
        normalized = {normalize_session_id(k): float(v) for k, v in self.per_group_seconds.items()}
        return normalized.get(sid, self.normal_seconds)

    def _compute_limit(
        self,
        group_id: SessionId | int,
        is_direct: bool,
        cooldown_scale: float = 1.0,
    ) -> float:
        if is_direct:
            return self.at_seconds
        sid = normalize_session_id(group_id)
        base_limit = self._lookup_group_limit(sid)
        if base_limit <= 0:
            return 0.0
        scaled = base_limit * max(_MIN_COOLDOWN_SCALE, cooldown_scale)
        return min(base_limit, max(self.at_seconds, scaled)) if cooldown_scale < 1.0 else scaled

    def remaining_seconds(
        self,
        group_id: SessionId | int,
        is_direct: bool,
        cooldown_scale: float = 1.0,
    ) -> float:
        """返回距离冷却结束还剩多少秒（已过冷却则返回 0.0）。"""
        sid = normalize_session_id(group_id)
        last = self._last_reply_ts.get(sid, 0.0)
        if last <= 0:
            return 0.0
        limit = self._compute_limit(sid, is_direct=is_direct, cooldown_scale=cooldown_scale)
        return max(0.0, limit - (time.monotonic() - last))

    def can_reply(
        self,
        group_id: SessionId | int,
        is_direct: bool,
        cooldown_scale: float = 1.0,
    ) -> bool:
        return (
            self.remaining_seconds(group_id, is_direct=is_direct, cooldown_scale=cooldown_scale)
            <= 0.0
        )

    def mark_replied(self, group_id: SessionId | int) -> None:
        self._last_reply_ts[normalize_session_id(group_id)] = time.monotonic()


class DynamicInterjectionTracker:
    """动态插话热度追踪器。"""

    def __init__(self) -> None:
        self._last_bot_reply_ts: dict[SessionId, float] = {}
        self._ambient_streak: dict[SessionId, int] = {}
        self._last_replied_users: dict[SessionId, set[UserId]] = {}

    def record_bot_reply(
        self,
        group_id: SessionId | int,
        *,
        is_direct: bool,
        active_window: float,
        replied_user_ids: Sequence[UserId | int] = (),
    ) -> None:
        sid = normalize_session_id(group_id)
        now = time.monotonic()
        last = self._last_bot_reply_ts.get(sid, 0.0)
        in_window = last > 0 and (now - last) <= active_window
        self._last_bot_reply_ts[sid] = now
        if replied_user_ids:
            self._last_replied_users[sid] = {normalize_user_id(uid) for uid in replied_user_ids}
        if is_direct:
            self._ambient_streak[sid] = 0
        else:
            self._ambient_streak[sid] = (self._ambient_streak.get(sid, 0) + 1) if in_window else 1

    def reset_group(self, group_id: SessionId | int) -> None:
        sid = normalize_session_id(group_id)
        self._last_bot_reply_ts.pop(sid, None)
        self._ambient_streak.pop(sid, None)
        self._last_replied_users.pop(sid, None)

    def is_in_active_window(self, group_id: SessionId | int, active_window: float) -> bool:
        """判断当前会话是否处于机器人刚发言后的「热聊追问窗口」内。"""
        sid = normalize_session_id(group_id)
        last = self._last_bot_reply_ts.get(sid, 0.0)
        return last > 0 and (time.monotonic() - last) <= max(0.0, active_window)

    def get_streak_state(self, group_id: SessionId | int, active_window: float) -> tuple[bool, int]:
        """返回 (是否处于热聊窗口内, 当前连续主动插话次数)。"""
        sid = normalize_session_id(group_id)
        in_window = self.is_in_active_window(sid, active_window)
        streak = self._ambient_streak.get(sid, 0) if in_window else 0
        return in_window, streak

    def get_reply_affinity(
        self,
        group_id: SessionId | int,
        user_id: UserId | int,
        active_window: float,
    ) -> tuple[bool, float | None]:
        """判断发言者是否是机器人刚刚在活跃窗口内回复过的对象，并返回距上次回复秒数。"""
        sid = normalize_session_id(group_id)
        uid = normalize_user_id(user_id)
        last = self._last_bot_reply_ts.get(sid, 0.0)
        if last <= 0:
            return False, None
        elapsed = max(0.0, time.monotonic() - last)
        if elapsed > max(0.0, active_window):
            return False, None
        return (uid in self._last_replied_users.get(sid, set())), elapsed

    def compute_effective_probability(
        self,
        *,
        group_id: SessionId | int,
        base_probability: float,
        is_owner: bool,
        idle_multiplier: float = 0.5,
        owner_multiplier: float = 2.5,
        streak_multiplier: float = 2.0,
        active_window: float = 90.0,
        max_ambient_streak: int = 4,
    ) -> tuple[float, float, str]:
        """计算当前会话本次消息的动态插话概率与冷却缩放。"""
        if base_probability <= 0:
            return 0.0, 1.0, "关闭"

        sid = normalize_session_id(group_id)
        now = time.monotonic()
        last = self._last_bot_reply_ts.get(sid, 0.0)
        in_active_window = last > 0 and (now - last) <= active_window
        streak = self._ambient_streak.get(sid, 0) if in_active_window else 0
        streak_boost_allowed = in_active_window and (streak < max_ambient_streak)

        if is_owner and streak_boost_allowed:
            prob = min(0.95, base_probability * max(owner_multiplier, streak_multiplier) * 1.2)
            return prob, 0.35, "主人+连聊提频"
        if is_owner:
            prob = min(0.95, base_probability * owner_multiplier)
            return prob, 0.5, "主人提频"
        if streak_boost_allowed:
            prob = min(0.90, base_probability * streak_multiplier)
            return prob, 0.4, "连聊提频"

        prob = max(0.0, min(1.0, base_probability * idle_multiplier))
        label = "连聊降温" if (in_active_window and streak >= max_ambient_streak) else "平时降频"
        return prob, 1.0, label


def should_trigger_reply(
    parsed: Any,
    bot_aliases: list[str],
    random_probability: float,
    cooldown: GroupCooldown,
    cooldown_scale: float = 1.0,
    is_reply_to_bot: bool = False,
) -> tuple[bool, bool]:
    """判断本次群消息是否应触发回复。

    Returns:
        (should_reply, is_direct_trigger)
    """
    called_by_name = any(alias and alias in parsed.text for alias in bot_aliases)
    is_direct = parsed.is_at_bot or called_by_name or is_reply_to_bot

    if is_direct:
        return cooldown.can_reply(parsed.session_id, is_direct=True), True

    if random_probability <= 0:
        return False, False
    if not (parsed.text or parsed.image_urls):
        return False, False
    if not cooldown.can_reply(parsed.session_id, is_direct=False, cooldown_scale=cooldown_scale):
        return False, False

    return (random.random() < random_probability), False


@dataclass
class ReplyLengthProfile:
    mode: str
    guidance: str
    max_output_tokens: int


# 不同回复档位对应的字数引导提示与最大输出 Token 上限配置
_LENGTH_PROFILES: dict[str, ReplyLengthProfile] = {
    "ambient": ReplyLengthProfile(
        mode="ambient",
        guidance="【字数控制：极短插话】只回 1 句很短的话（尽量 20 字以内），像路过顺嘴接个梗或吐槽，绝不展开解释，也不要反问。",
        max_output_tokens=220,
    ),
    "short": ReplyLengthProfile(
        mode="short",
        guidance="【字数控制：极简回复】只用 1 句话说完（尽量 25 字以内），短平快、不啰嗦、不主动反问。",
        max_output_tokens=240,
    ),
    "casual": ReplyLengthProfile(
        mode="casual",
        guidance="【字数控制：日常闲聊】像真人 QQ 群聊天一样简短自然，1~2 句话（约 15~45 字），直接接话，不要长篇大论或连续追问。",
        max_output_tokens=320,
    ),
}


def resolve_reply_length_profile(
    *,
    verbosity: str,
    text: str,
    is_direct: bool,
    has_images: bool = False,
) -> ReplyLengthProfile:
    """根据全局话量档位与当前消息场景，自适应选择回复字数策略（保持群聊简短风格）。"""
    if verbosity == "short":
        return _LENGTH_PROFILES["short"]
    if verbosity == "normal":
        return _LENGTH_PROFILES["ambient"] if not is_direct else _LENGTH_PROFILES["casual"]

    if not is_direct:
        return _LENGTH_PROFILES["ambient"]

    cleaned = text.strip()
    if (has_images and len(cleaned) <= 8) or len(cleaned) <= 6:
        return _LENGTH_PROFILES["short"]
    return _LENGTH_PROFILES["casual"]


def extract_command_text(
    text: str,
    prefix: str,
    *,
    allow_bare: bool = False,
) -> str | None:
    """解析带提示词前缀的斜杠指令（如 `暮暮/帮助`、`暮暮 /总结 今天`）。"""
    cleaned = text.strip()
    if not cleaned:
        return None
    clean_prefix = prefix.strip()
    if clean_prefix and cleaned.startswith(clean_prefix):
        rest = cleaned[len(clean_prefix) :].lstrip(" \t:：")
        if rest.startswith("/"):
            return rest
        return None
    if (not clean_prefix or allow_bare) and cleaned.startswith("/"):
        return cleaned
    return None


class MessageDebouncer[T]:
    """按会话合并短时间内连发的多条消息，防打断并节省 API 调用。"""

    def __init__(
        self,
        *,
        on_flush: Callable[[SessionId, list[T]], Awaitable[None]],
        get_delay: Callable[[], float],
        max_items: int = 5,
    ) -> None:
        self._on_flush = on_flush
        self._get_delay = get_delay
        self._max_items = max(1, max_items)
        self._buffers: dict[SessionId, list[T]] = {}
        self._first_ts: dict[SessionId, float] = {}
        self._timers: dict[SessionId, asyncio.Task[Any]] = {}
        self._flush_tasks: set[asyncio.Task[Any]] = set()

    def has_pending(self, session_id: SessionId | int) -> bool:
        return bool(self._buffers.get(normalize_session_id(session_id)))

    def peek_items(self, session_id: SessionId | int) -> list[T]:
        return list(self._buffers.get(normalize_session_id(session_id), ()))

    def clear_session(self, session_id: SessionId | int) -> None:
        """取消并清空指定会话尚未触发的连发缓冲（用于 /清空上下文 与 /静音）。"""
        sid = normalize_session_id(session_id)
        timer = self._timers.pop(sid, None)
        if timer is not None and not timer.done():
            timer.cancel()
        self._buffers.pop(sid, None)
        self._first_ts.pop(sid, None)

    def push(
        self,
        session_id: SessionId | int,
        item: T,
        *,
        delay_override: float | None = None,
    ) -> None:
        sid = normalize_session_id(session_id)
        raw_delay = self._get_delay() if delay_override is None else delay_override
        delay = max(0.0, float(raw_delay))
        buf = self._buffers.setdefault(sid, [])
        now = time.monotonic()
        if not buf:
            self._first_ts[sid] = now
        buf.append(item)

        old_timer = self._timers.pop(sid, None)
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()

        max_wait = max(delay * 3.0, 5.0)
        elapsed = now - self._first_ts.get(sid, now)

        if delay <= 0.0 or len(buf) >= self._max_items or elapsed >= max_wait:
            self._trigger_flush_now(sid)
            return

        remaining_cap = max(0.05, max_wait - elapsed)
        wait_time = min(delay, remaining_cap)
        self._timers[sid] = asyncio.create_task(self._wait_and_flush(sid, wait_time))

    async def _wait_and_flush(self, session_id: SessionId, wait_time: float) -> None:
        try:
            await asyncio.sleep(wait_time)
        except asyncio.CancelledError:
            return
        self._timers.pop(session_id, None)
        self._trigger_flush_now(session_id)

    def _trigger_flush_now(self, session_id: SessionId) -> None:
        items = self._buffers.pop(session_id, None)
        self._first_ts.pop(session_id, None)
        if not items:
            return
        task = asyncio.create_task(self._run_flush(session_id, items))
        self._flush_tasks.add(task)
        task.add_done_callback(self._flush_tasks.discard)

    async def _run_flush(self, session_id: SessionId, items: list[T]) -> None:
        try:
            await self._on_flush(session_id, items)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("合并消息回调执行失败 (session=%s): %s", session_id, exc)

    async def cancel_all(self) -> None:
        for timer in list(self._timers.values()):
            timer.cancel()
        self._timers.clear()
        self._buffers.clear()
        self._first_ts.clear()
        for task in list(self._flush_tasks):
            task.cancel()
        if self._flush_tasks:
            await asyncio.gather(*self._flush_tasks, return_exceptions=True)


# 匹配模型返回的自主跳过信号（兼容 `[PASS]`、`【skip】`、中文跳过标记及末尾标点）
_PASS_REPLY_RE = re.compile(
    r"^\s*(?:\[|【|\()?\s*(?:pass|skip|跳过|不说话|沉默)\s*(?:\]|】|\))?\s*[。.!！~～]*\s*$",
    re.IGNORECASE,
)
# 识别编号列表、项目符号、章节标题或代码块等结构化排版行（命中时不强行拆气泡）
_STRUCTURED_LINE_RE = re.compile(r"^\s*(?:\d+[.、\)]|[-*•]|【|```)")


def is_pass_reply(text: str) -> bool:
    """判断模型是否返回了自主跳过信号（如 [PASS]），表示当前插话没必要、默默潜水。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    return bool(_PASS_REPLY_RE.match(cleaned))


def clean_human_bubble_text(text: str) -> str:
    """去掉单条 QQ 气泡末尾刻板的单个中文句号，保留问号、感叹号、波浪号与省略号。"""
    s = (text or "").strip()
    if not s:
        return ""
    if s.endswith("。") and not s.endswith("。。") and not s.endswith("……"):
        s = s[:-1].rstrip()
    return s


def split_human_bubbles(
    text: str,
    *,
    max_bubbles: int = 3,
    strip_trailing_period: bool = True,
) -> list[str]:
    """将日常聊天回复拆成 1~max_bubbles 条自然 QQ 短气泡，避免整段书面感。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return []

    raw_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not raw_lines:
        return []

    if (
        max_bubbles <= 1
        or "```" in cleaned
        or sum(1 for ln in raw_lines if _STRUCTURED_LINE_RE.match(ln)) >= 2
    ):
        return [cleaned]

    parts: list[str]
    if len(raw_lines) > 1:
        parts = raw_lines
    else:
        single = raw_lines[0]
        if len(single) >= 22 and ("。" in single[:-1] or "；" in single[:-1]):
            candidate = [
                seg.strip()
                for seg in re.split(r"(?<=[^。])(?:。|；)(?=[^。])", single)
                if seg.strip()
            ]
            if len(candidate) >= 2 and all(len(seg) >= 3 for seg in candidate):
                parts = candidate
            else:
                parts = [single]
        else:
            parts = [single]

    if len(parts) > max_bubbles:
        head = parts[: max_bubbles - 1]
        tail = " ".join(parts[max_bubbles - 1 :])
        parts = head + [tail]

    result: list[str] = []
    for part in parts:
        item = clean_human_bubble_text(part) if strip_trailing_period else part.strip()
        if item:
            result.append(item)
    return result or [cleaned]


def compute_bubble_typing_delay(
    text: str,
    delay_scale: float = 1.0,
    *,
    rng: random.Random | None = None,
) -> float:
    """根据下一条气泡的字数模拟真人敲字停顿（约 0.6~2.4 秒，支持 [0.75, 1.35] 有界缩放）。"""
    base = 0.45 + len((text or "").strip()) * 0.08
    jitter = rng.uniform(-0.18, 0.22) if rng is not None else random.uniform(-0.18, 0.22)
    base_delay = max(_BUBBLE_TYPING_MIN_SECONDS, min(_BUBBLE_TYPING_MAX_SECONDS, base + jitter))
    if isinstance(delay_scale, bool):
        scale = 1.0
    else:
        try:
            parsed = float(delay_scale)
        except (TypeError, ValueError):
            parsed = 1.0
        scale = (
            max(_BUBBLE_DELAY_SCALE_MIN, min(_BUBBLE_DELAY_SCALE_MAX, parsed))
            if math.isfinite(parsed)
            else 1.0
        )
    return base_delay if scale == 1.0 else base_delay * scale


@dataclass
class _PeerSessionState:
    rounds: int = 0
    last_reply_ts: float = 0.0
    cooldown_until: float = 0.0


class BotPeerBreaker:
    """友军机器人互聊轮数熔断器（方案 A）：限轮数 + 强间隔 + 超限进熔断冷却。

    - 允许同一群内与 `BOT_PEER_USERS` 最多来回聊 `max_rounds` 轮（默认 2 轮）；
    - 每轮强制间隔 `round_interval_range`（默认 8~15 秒），避免秒回互刷；
    - 达到上限后进入 `cooldown_seconds`（默认 240 秒 / 4 分钟）互聊冷却，期间只记上下文不回复；
    - 人类群友插话可清零尚未熔断时的连续轮数，但不会解除已触发的熔断冷却。
    """

    def __init__(self, *, rng: random.Random | None = None) -> None:
        self._states: dict[SessionId, _PeerSessionState] = {}
        self._rng = rng or random.Random()

    def _get(self, session_id: SessionId | int) -> _PeerSessionState:
        key = normalize_session_id(session_id)
        st = self._states.get(key)
        if st is None:
            st = _PeerSessionState()
            self._states[key] = st
        return st

    def on_human_message(self, session_id: SessionId | int, *, now: float | None = None) -> None:
        """人类群友发言时重置未熔断的连续互聊轮数（不提前解除已触发的熔断冷却）。"""
        st = self._get(session_id)
        ts = time.monotonic() if now is None else float(now)
        if st.cooldown_until <= ts and st.rounds > 0:
            st.rounds = 0

    def remaining_cooldown(self, session_id: SessionId | int, *, now: float | None = None) -> float:
        st = self._get(session_id)
        ts = time.monotonic() if now is None else float(now)
        return max(0.0, st.cooldown_until - ts)

    def evaluate_peer_message(
        self,
        session_id: SessionId | int,
        *,
        max_rounds: int = 2,
        round_interval_range: tuple[float, float] = (8.0, 15.0),
        cooldown_seconds: float = 240.0,
        now: float | None = None,
    ) -> tuple[bool, float, str]:
        """评估同伙机器人发来的消息：返回 `(是否放行, 强制延迟秒数, 原因标签)`。"""
        ts = time.monotonic() if now is None else float(now)
        if max_rounds <= 0:
            return (False, 0.0, "peer_disabled")

        st = self._get(session_id)
        if st.cooldown_until > ts:
            return (False, 0.0, "peer_cooldown")

        if st.cooldown_until > 0.0 and ts >= st.cooldown_until:
            st.cooldown_until = 0.0
            st.rounds = 0

        if st.rounds >= max_rounds:
            st.cooldown_until = ts + max(0.0, float(cooldown_seconds))
            st.rounds = 0
            return (False, 0.0, "peer_breaker_tripped")

        low, high = round_interval_range
        low = max(0.0, float(low))
        high = max(low, float(high))
        target_interval = self._rng.uniform(low, high) if high > low else low
        if st.last_reply_ts > 0.0:
            elapsed = max(0.0, ts - st.last_reply_ts)
            delay = max(0.0, target_interval - elapsed)
        else:
            delay = target_interval
        return (True, delay, "peer_allowed")

    def record_peer_reply(
        self,
        session_id: SessionId | int,
        *,
        max_rounds: int = 2,
        cooldown_seconds: float = 240.0,
        now: float | None = None,
    ) -> tuple[int, bool]:
        """记录完成一次对同伙机器人的回复；返回 `(当前轮数, 是否刚触发熔断)`。"""
        ts = time.monotonic() if now is None else float(now)
        st = self._get(session_id)
        st.rounds += 1
        st.last_reply_ts = ts
        if max_rounds > 0 and st.rounds >= max_rounds:
            st.cooldown_until = ts + max(0.0, float(cooldown_seconds))
            reached = st.rounds
            st.rounds = 0
            return (reached, True)
        return (st.rounds, False)


__all__ = [
    "BotPeerBreaker",
    "CatchphraseEntry",
    "CatchphraseManager",
    "DynamicInterjectionTracker",
    "GroupCooldown",
    "MAX_IMAGE_BYTES",
    "MAX_IMAGE_EDGE",
    "MemeMatch",
    "MemeManager",
    "MemeRule",
    "MessageDebouncer",
    "PreparedImage",
    "ReplyLengthProfile",
    "StickerManager",
    "_process_image_sync",
    "clean_human_bubble_text",
    "compute_bubble_typing_delay",
    "download_and_prepare_image",
    "download_and_prepare_images",
    "encode_file_to_base64",
    "extract_command_text",
    "extract_sticker_tag",
    "format_current_time",
    "format_timestamp",
    "is_pass_reply",
    "resolve_reply_length_profile",
    "should_trigger_reply",
    "split_human_bubbles",
]
