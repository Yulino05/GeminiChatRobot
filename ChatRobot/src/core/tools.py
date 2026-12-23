"""全平台共用对话节奏控制工具：冷却、动态插话、字数档位、连发合并、多气泡拆分与 [PASS] 解析。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import random
import re
import time
from typing import Any, Awaitable, Callable, Generic, Sequence, TypeVar

from core.content_assets import (
    CatchphraseEntry,
    CatchphraseManager,
    MemeMatch,
    MemeManager,
    MemeRule,
    StickerManager,
    extract_sticker_tag,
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


class GroupCooldown:
    """按群维护发言冷却，防止刷屏和触发 QQ 风控（支持按群单独覆盖冷却时长）。"""

    def __init__(
        self,
        normal_seconds: float = 5.0,
        at_seconds: float = 1.5,
        per_group_seconds: dict[int, float] | None = None,
    ) -> None:
        self.normal_seconds = normal_seconds
        self.at_seconds = at_seconds
        self.per_group_seconds: dict[int, float] = dict(per_group_seconds or {})
        self._last_reply_ts: dict[int, float] = {}

    def _compute_limit(
        self,
        group_id: int,
        is_direct: bool,
        cooldown_scale: float = 1.0,
    ) -> float:
        if is_direct:
            return self.at_seconds
        base_limit = self.per_group_seconds.get(group_id, self.normal_seconds)
        if base_limit <= 0:
            return 0.0
        scaled = base_limit * max(_MIN_COOLDOWN_SCALE, cooldown_scale)
        return min(base_limit, max(self.at_seconds, scaled)) if cooldown_scale < 1.0 else scaled

    def remaining_seconds(
        self,
        group_id: int,
        is_direct: bool,
        cooldown_scale: float = 1.0,
    ) -> float:
        """返回距离冷却结束还剩多少秒（已过冷却则返回 0.0）。"""
        last = self._last_reply_ts.get(group_id, 0.0)
        if last <= 0:
            return 0.0
        limit = self._compute_limit(group_id, is_direct=is_direct, cooldown_scale=cooldown_scale)
        return max(0.0, limit - (time.monotonic() - last))

    def can_reply(
        self,
        group_id: int,
        is_direct: bool,
        cooldown_scale: float = 1.0,
    ) -> bool:
        return self.remaining_seconds(group_id, is_direct=is_direct, cooldown_scale=cooldown_scale) <= 0.0

    def mark_replied(self, group_id: int) -> None:
        self._last_reply_ts[group_id] = time.monotonic()


class DynamicInterjectionTracker:
    """动态插话热度追踪器：

    - 检测到主人发言时：临时大幅提高插话概率并适度缩短冷却；
    - 机器人刚发言/连续发言（活跃窗口内且未达连说上限）时：临时提高插话概率保持对话连贯；
    - 其余普通时间：按降频倍率降低插话概率，保持克制不刷屏。
    """

    def __init__(self) -> None:
        self._last_bot_reply_ts: dict[int, float] = {}
        self._ambient_streak: dict[int, int] = {}
        self._last_replied_users: dict[int, set[int]] = {}

    def record_bot_reply(
        self,
        group_id: int,
        *,
        is_direct: bool,
        active_window: float,
        replied_user_ids: Sequence[int] = (),
    ) -> None:
        now = time.monotonic()
        last = self._last_bot_reply_ts.get(group_id, 0.0)
        in_window = last > 0 and (now - last) <= active_window
        self._last_bot_reply_ts[group_id] = now
        if replied_user_ids:
            self._last_replied_users[group_id] = {int(uid) for uid in replied_user_ids}
        if is_direct:
            self._ambient_streak[group_id] = 0
        else:
            self._ambient_streak[group_id] = (self._ambient_streak.get(group_id, 0) + 1) if in_window else 1

    def reset_group(self, group_id: int) -> None:
        self._last_bot_reply_ts.pop(group_id, None)
        self._ambient_streak.pop(group_id, None)
        self._last_replied_users.pop(group_id, None)

    def is_in_active_window(self, group_id: int, active_window: float) -> bool:
        """判断当前会话是否处于机器人刚发言后的「热聊追问窗口」内。"""
        last = self._last_bot_reply_ts.get(group_id, 0.0)
        return last > 0 and (time.monotonic() - last) <= max(0.0, active_window)

    def get_streak_state(self, group_id: int, active_window: float) -> tuple[bool, int]:
        """返回 (是否处于热聊窗口内, 当前连续主动插话次数)。"""
        in_window = self.is_in_active_window(group_id, active_window)
        streak = self._ambient_streak.get(group_id, 0) if in_window else 0
        return in_window, streak

    def get_reply_affinity(
        self,
        group_id: int,
        user_id: int,
        active_window: float,
    ) -> tuple[bool, float | None]:
        """判断发言者是否是机器人刚刚在活跃窗口内回复过的对象，并返回距上次回复秒数。"""
        last = self._last_bot_reply_ts.get(group_id, 0.0)
        if last <= 0:
            return False, None
        elapsed = max(0.0, time.monotonic() - last)
        if elapsed > max(0.0, active_window):
            return False, None
        return (int(user_id) in self._last_replied_users.get(group_id, set())), elapsed

    def compute_effective_probability(
        self,
        *,
        group_id: int,
        base_probability: float,
        is_owner: bool,
        idle_multiplier: float = 0.5,
        owner_multiplier: float = 2.5,
        streak_multiplier: float = 2.0,
        active_window: float = 90.0,
        max_ambient_streak: int = 4,
    ) -> tuple[float, float, str]:
        """计算当前群本次消息的动态插话概率与冷却缩放。

        Returns:
            (effective_probability, cooldown_scale, mode_label)
        """
        if base_probability <= 0:
            return 0.0, 1.0, "关闭"

        now = time.monotonic()
        last = self._last_bot_reply_ts.get(group_id, 0.0)
        in_active_window = last > 0 and (now - last) <= active_window
        streak = self._ambient_streak.get(group_id, 0) if in_active_window else 0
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
        return cooldown.can_reply(parsed.group_id, is_direct=True), True

    if random_probability <= 0:
        return False, False
    if not (parsed.text or parsed.image_urls):
        return False, False
    if not cooldown.can_reply(parsed.group_id, is_direct=False, cooldown_scale=cooldown_scale):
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


class MessageDebouncer(Generic[T]):
    """按会话合并短时间内连发的多条消息，防打断并节省 API 调用。"""

    def __init__(
        self,
        *,
        on_flush: Callable[[int, list[T]], Awaitable[None]],
        get_delay: Callable[[], float],
        max_items: int = 5,
    ) -> None:
        self._on_flush = on_flush
        self._get_delay = get_delay
        self._max_items = max(1, max_items)
        self._buffers: dict[int, list[T]] = {}
        self._first_ts: dict[int, float] = {}
        self._timers: dict[int, asyncio.Task[Any]] = {}
        self._flush_tasks: set[asyncio.Task[Any]] = set()

    def has_pending(self, session_id: int) -> bool:
        return bool(self._buffers.get(session_id))

    def peek_items(self, session_id: int) -> list[T]:
        return list(self._buffers.get(session_id, ()))

    def clear_session(self, session_id: int) -> None:
        """取消并清空指定会话尚未触发的连发缓冲（用于 /清空上下文 与 /静音）。"""
        timer = self._timers.pop(session_id, None)
        if timer is not None and not timer.done():
            timer.cancel()
        self._buffers.pop(session_id, None)
        self._first_ts.pop(session_id, None)

    def push(
        self,
        session_id: int,
        item: T,
        *,
        delay_override: float | None = None,
    ) -> None:
        raw_delay = self._get_delay() if delay_override is None else delay_override
        delay = max(0.0, float(raw_delay))
        buf = self._buffers.setdefault(session_id, [])
        now = time.monotonic()
        if not buf:
            self._first_ts[session_id] = now
        buf.append(item)

        old_timer = self._timers.pop(session_id, None)
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()

        max_wait = max(delay * 3.0, 5.0)
        elapsed = now - self._first_ts.get(session_id, now)

        if delay <= 0.0 or len(buf) >= self._max_items or elapsed >= max_wait:
            self._trigger_flush_now(session_id)
            return

        remaining_cap = max(0.05, max_wait - elapsed)
        wait_time = min(delay, remaining_cap)
        self._timers[session_id] = asyncio.create_task(self._wait_and_flush(session_id, wait_time))

    async def _wait_and_flush(self, session_id: int, wait_time: float) -> None:
        try:
            await asyncio.sleep(wait_time)
        except asyncio.CancelledError:
            return
        self._timers.pop(session_id, None)
        self._trigger_flush_now(session_id)

    def _trigger_flush_now(self, session_id: int) -> None:
        items = self._buffers.pop(session_id, None)
        self._first_ts.pop(session_id, None)
        if not items:
            return
        task = asyncio.create_task(self._run_flush(session_id, items))
        self._flush_tasks.add(task)
        task.add_done_callback(self._flush_tasks.discard)

    async def _run_flush(self, session_id: int, items: list[T]) -> None:
        try:
            await self._on_flush(session_id, items)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("合并消息回调执行失败 (session=%d): %s", session_id, exc)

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


def compute_bubble_typing_delay(text: str) -> float:
    """根据下一条气泡的字数模拟真人敲字停顿（约 0.6~2.4 秒）。"""
    base = 0.45 + len((text or "").strip()) * 0.08
    jitter = random.uniform(-0.18, 0.22)
    return max(_BUBBLE_TYPING_MIN_SECONDS, min(_BUBBLE_TYPING_MAX_SECONDS, base + jitter))


__all__ = [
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
