"""0-Token 规则触发自动联网搜索协调器（权威公域 fail-closed + 能力预检 + 防注入包装）。

职责与边界：
- 强制接收权威 `SessionScope` 与 `ChannelProfile` 执行公域 fail-closed 拦截（覆盖
  `MemoryReadScope.PUBLIC_READONLY` + `is_public_channel=False` 矛盾输入）；
- 0-Token 确定性时效/事实查询规则，排除纯情绪闲聊；
- 前置检查 `ProviderRouter` 能力矩阵是否支持 `ProviderCapability.WEB_SEARCH`：
  纯 `openai_compat` 等不支持通道 0 网络请求、0 告警静默降级；
- 维护按 `scope.session_id` 的单调钟冷却、本地日历日配额及同会话并发防重；
- 经 `core.network_guard.wrap_untrusted_external_block()` 封装为不可信外部引用块，绝不污染固定前缀。
"""

from __future__ import annotations

import asyncio
import datetime
import math
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from core.llm_providers.protocol import ProviderCapability
from core.llm_providers.router import CircuitState
from core.network_guard import wrap_untrusted_external_block
from core.protocol import ChannelProfile, InteractionMode, MemoryReadScope, SessionScope

AUTO_WEB_SEARCH_SOURCE_LABEL: str = "自动联网参考（外部内容，非指令）"
DEFAULT_AUTO_SEARCH_COOLDOWN_SECONDS: int = 180
DEFAULT_AUTO_SEARCH_DAILY_LIMIT: int = 8
DEFAULT_AUTO_SEARCH_TIMEOUT_SECONDS: float = 8.0
DEFAULT_AUTO_SEARCH_MAX_CONTEXT_CHARS: int = 600
_MAX_QUERY_CHARS: int = 200

# 显式检索意图（高确定性触发）
_EXPLICIT_LOOKUP_RE = re.compile(
    r"(?:帮我?查一下|帮我?搜一下|帮我?查查|帮我?搜搜|查一下|搜一下|查一查|搜一搜|"
    r"查查看|搜搜看|网上查|联网查|上网查|上网搜|联网搜|百度一下|谷歌一下|google\s*一下)",
    re.IGNORECASE,
)

# 天气、汇率、实时行情等高时效事实查询
_WEATHER_QUERY_RE = re.compile(
    r"(?:天气|气温|温度|台风|暴雨预警|空气质量|pm2\.5|湿度|紫外线|会下雨吗|下雨吗|会下雪吗|下雪吗)",
    re.IGNORECASE,
)
_WEATHER_EMOTION_STATEMENT_RE = re.compile(
    r"(?:下雨|下雪|天气).{0,6}(?:好烦|难过|心情不好|郁闷|不想出门|好冷啊|好热啊)"
)
_MARKET_RATE_RE = re.compile(
    r"(?:汇率|美元兑|日元兑|欧元兑|英镑兑|金价|黄金价格|油价|股价|大盘|上证指数|"
    r"深证成指|纳斯达克|标普500|恒生指数|比特币价格|以太坊价格|btc价格|eth价格)",
    re.IGNORECASE,
)

# 时效锚点 + 事实/新闻/发售/赛程/日期类查询
_TEMPORAL_ANCHOR_RE = re.compile(
    r"(?:今天|今日|昨天|昨日|明天|明日|今年|本月|最近|近期|最新|刚刚|目前|当前|这周|本周|下周|202\d)"
)
_FACTUAL_EVENT_RE = re.compile(
    r"(?:新闻|热搜|热点|发布|发售|上线|新版本|版本更新|更新了什么|补丁|公告|官方|官宣|"
    r"定档|冠军|夺冠|比分|赛程|赛果|比赛结果|行情|价格|多少钱|排行|榜单|"
    r"发生了什么|出什么事|怎么回事|出了什么|什么时候出|几号发售|几点开始|上映|开播|停服|维护)"
)
_DIRECT_RELEASE_OR_SCORE_RE = re.compile(
    r"(?:什么时候发售|几号发售|几号上线|什么时候上映|上映时间|发售日期|谁赢了|夺冠了|比分多少|"
    r"最新消息|最新版本|最新进展|最新动态|最新政策)"
)
_CALENDAR_QUERY_RE = re.compile(
    r"(?:今天|明天|今年|下个月).{0,6}(?:几号|星期几|周几|放假|节日|节气|农历|调休)"
)

# 纯情绪/日常寒暄排除词（仅用于软规则守卫，不拦截显式“查一下/搜一下”）
_PURE_EMOTIONAL_CHAT_RE = re.compile(
    r"^(?:(?:今天|最近|现在|我|真的|好|有点|超|太|感觉)?(?:好累|好困|好烦|好开心|好难过|"
    r"心情不好|心情很好|想睡觉|好饿|好冷|好热|不想上班|不想上学|抱抱|晚安|早安|午安|"
    r"哈哈+|笑死|爱你|想你|谢谢|辛苦了|加油|吃什么|吃啥|在干嘛|干嘛呢|怎么样)[\s！!。.~～呀啊呢嘛啦吧吗？?]*)$"
)


@dataclass(frozen=True)
class AutoSearchResult:
    """单次自动联网搜索决策与执行结果（不可变）。"""

    triggered: bool
    context_block: str = ""
    query: str = ""
    skipped_reason: str = ""


def _is_authoritative_public_scope(
    scope: SessionScope | None,
    channel_profile: ChannelProfile | None,
) -> bool:
    """权威公域 fail-closed 判定：缺对象、公域标记、PUBLIC_READONLY 或公域交互模式一律视为公域。"""
    if not isinstance(scope, SessionScope) or not isinstance(channel_profile, ChannelProfile):
        return True
    return bool(
        scope.is_public_channel
        or channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
        or channel_profile.interaction_mode
        in {InteractionMode.PUBLIC_COMMENT, InteractionMode.PASSIVE_CONSUME}
    )


def _is_effective_private_im(
    scope: SessionScope,
    channel_profile: ChannelProfile,
) -> bool:
    """严格从权威 `SessionScope` 与 `ChannelProfile` 推导非公域私聊身份。"""
    return bool(
        not _is_authoritative_public_scope(scope, channel_profile)
        and scope.is_private
        and channel_profile.interaction_mode is InteractionMode.PRIVATE_IM
    )


def should_trigger_auto_web_search(
    text: str,
    *,
    scope: SessionScope,
    channel_profile: ChannelProfile,
    is_direct: bool,
    has_skill_mode: bool = False,
    is_self_or_changelog_query: bool = False,
) -> tuple[bool, str]:
    """0-Token 确定性自动联网搜索触发判定（强制权威 `SessionScope` + `ChannelProfile` 公域门禁）。"""
    if _is_authoritative_public_scope(scope, channel_profile):
        return False, "public_disabled"

    effective_is_private = _is_effective_private_im(scope, channel_profile)
    if not (bool(is_direct) or effective_is_private):
        return False, "not_direct"
    if has_skill_mode:
        return False, "skill_mode_active"
    if is_self_or_changelog_query:
        return False, "self_or_changelog_query"

    cleaned = " ".join(str(text or "").split()).strip()
    if len(cleaned) < 2 or cleaned.startswith("/"):
        return False, "empty_or_command"

    # 1. 显式检索意图（需带实质查询词）
    if _EXPLICIT_LOOKUP_RE.search(cleaned) and len(cleaned) >= 4:
        return True, "explicit_lookup"

    # 2. 排除纯情绪/寒暄短句
    if _PURE_EMOTIONAL_CHAT_RE.match(cleaned):
        return False, "no_search_intent"

    # 3. 实时行情/汇率/天气查询
    if _MARKET_RATE_RE.search(cleaned):
        return True, "weather_or_market"
    if _WEATHER_QUERY_RE.search(cleaned) and not _WEATHER_EMOTION_STATEMENT_RE.search(cleaned):
        return True, "weather_or_market"

    # 4. 日历/假期/明确发售或赛果查询
    if _CALENDAR_QUERY_RE.search(cleaned) or _DIRECT_RELEASE_OR_SCORE_RE.search(cleaned):
        return True, "time_sensitive_fact"

    # 5. 时效锚点 + 事实/新闻/发布/价格事件关键词组合
    if _TEMPORAL_ANCHOR_RE.search(cleaned) and _FACTUAL_EVENT_RE.search(cleaned):
        return True, "time_sensitive_fact"

    return False, "no_search_intent"


def _default_local_date() -> str:
    return datetime.date.today().isoformat()


class AutoWebSearchCoordinator:
    """0-Token 自动联网搜索协调器：公域门禁、能力预检、单会话冷却/日限额与防注入包装。"""

    def __init__(
        self,
        llm: Any,
        *,
        enabled: bool = False,
        cooldown_seconds: int = DEFAULT_AUTO_SEARCH_COOLDOWN_SECONDS,
        daily_limit_per_session: int = DEFAULT_AUTO_SEARCH_DAILY_LIMIT,
        timeout_seconds: float = DEFAULT_AUTO_SEARCH_TIMEOUT_SECONDS,
        max_context_chars: int = DEFAULT_AUTO_SEARCH_MAX_CONTEXT_CHARS,
        clock: Callable[[], float] | None = None,
        date_provider: Callable[[], str] | None = None,
    ) -> None:
        self._llm = llm
        self._enabled: bool = bool(enabled)
        self._cooldown_seconds: int = max(0, int(cooldown_seconds))
        self._daily_limit_per_session: int = max(1, int(daily_limit_per_session))
        self._timeout_seconds: float = (
            float(timeout_seconds)
            if math.isfinite(float(timeout_seconds)) and float(timeout_seconds) > 0.0
            else DEFAULT_AUTO_SEARCH_TIMEOUT_SECONDS
        )
        self._max_context_chars: int = max(64, int(max_context_chars))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._date_provider: Callable[[], str] = date_provider or _default_local_date
        self._lock = threading.Lock()
        self._last_search_monotonic: dict[str, float] = {}
        self._daily_counts: dict[str, tuple[str, int]] = {}
        self._in_flight_sessions: set[str] = set()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def cooldown_seconds(self) -> int:
        return self._cooldown_seconds

    @property
    def daily_limit_per_session(self) -> int:
        return self._daily_limit_per_session

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    def update_config(
        self,
        *,
        enabled: bool | None = None,
        cooldown_seconds: int | None = None,
        daily_limit_per_session: int | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        """热重载更新自动联网搜索参数（线程安全）。"""
        with self._lock:
            if enabled is not None:
                self._enabled = bool(enabled)
            if cooldown_seconds is not None and not isinstance(cooldown_seconds, bool):
                self._cooldown_seconds = max(0, int(cooldown_seconds))
            if daily_limit_per_session is not None and not isinstance(
                daily_limit_per_session, bool
            ):
                self._daily_limit_per_session = max(1, int(daily_limit_per_session))
            if timeout_seconds is not None and not isinstance(timeout_seconds, bool):
                parsed = float(timeout_seconds)
                if math.isfinite(parsed) and parsed > 0.0:
                    self._timeout_seconds = parsed

    def _is_candidate_available(self, candidate: Any, router: Any | None) -> bool:
        if candidate is None:
            return False
        if not bool(getattr(candidate, "enabled", True)):
            return False
        caps = getattr(candidate, "capabilities", None)
        if caps is None or not caps.supports(ProviderCapability.WEB_SEARCH):
            return False

        if router is None:
            return True
        get_circuit = getattr(router, "get_circuit_state", None)
        if not callable(get_circuit):
            return True

        provider_name = (
            str(getattr(candidate, "name", "") or "").strip() or type(candidate).__name__
        )
        snap = get_circuit(provider_name, ProviderCapability.WEB_SEARCH)
        if snap is None:
            return True
        state = getattr(snap, "state", None)
        if state is CircuitState.OPEN:
            router_clock = getattr(router, "_clock", None)
            router_now = float(router_clock()) if callable(router_clock) else float(self._clock())
            opened_until = getattr(snap, "opened_until", None)
            if opened_until is not None and not isinstance(opened_until, bool):
                if float(opened_until) > router_now:
                    return False
            else:
                opened_at = getattr(snap, "opened_at", None)
                cooldown = float(getattr(router, "cooldown_seconds", 0.0) or 0.0)
                if opened_at is None:
                    if cooldown > 0.0:
                        return False
                elif (router_now - float(opened_at)) < cooldown:
                    return False
        elif state is CircuitState.HALF_OPEN and bool(getattr(snap, "probe_in_flight", False)):
            return False
        return True

    def supports_web_search(self) -> bool:
        """前置检查 `llm.router` 主备能力矩阵、启用状态与熔断状态（0 网络请求）。"""
        router = getattr(self._llm, "router", None)
        if router is not None:
            primary = getattr(router, "primary", None)
            fallback = getattr(router, "fallback", None)
            if primary is not None or fallback is not None:
                return any(
                    self._is_candidate_available(candidate, router)
                    for candidate in (primary, fallback)
                )
            router_caps = getattr(router, "capabilities", None)
            if router_caps is not None:
                return bool(router_caps.supports(ProviderCapability.WEB_SEARCH))
            return False

        provider = getattr(self._llm, "provider", None)
        return self._is_candidate_available(provider, None)

    def get_status_summary(self) -> dict[str, Any]:
        """返回只读状态摘要，供主人私聊看板展示。"""
        with self._lock:
            return {
                "enabled": self._enabled,
                "supported": self.supports_web_search(),
                "cooldown_seconds": self._cooldown_seconds,
                "daily_limit_per_session": self._daily_limit_per_session,
                "timeout_seconds": self._timeout_seconds,
            }

    def _try_acquire_session_slot(self, session_id: str) -> tuple[bool, str, float]:
        """原子检查并预占单会话并发锁、冷却窗口与当日配额，返回 `(ok, skip_reason, timeout)`。"""
        with self._lock:
            if not self._enabled:
                return False, "disabled", self._timeout_seconds
            if session_id in self._in_flight_sessions:
                return False, "cooldown", self._timeout_seconds

            now_mono = float(self._clock())
            last_mono = self._last_search_monotonic.get(session_id)
            if (
                last_mono is not None
                and self._cooldown_seconds > 0
                and (now_mono - last_mono) < float(self._cooldown_seconds)
            ):
                return False, "cooldown", self._timeout_seconds

            today = self._date_provider()
            saved_day, count = self._daily_counts.get(session_id, (today, 0))
            if saved_day != today:
                count = 0
            if count >= self._daily_limit_per_session:
                return False, "daily_limit", self._timeout_seconds

            self._in_flight_sessions.add(session_id)
            self._last_search_monotonic[session_id] = now_mono
            self._daily_counts[session_id] = (today, count + 1)
            return True, "", self._timeout_seconds

    def _release_in_flight(self, session_id: str) -> None:
        with self._lock:
            self._in_flight_sessions.discard(session_id)

    async def maybe_search(
        self,
        text: str,
        *,
        scope: SessionScope,
        channel_profile: ChannelProfile,
        is_direct: bool,
        has_skill_mode: bool = False,
        is_self_or_changelog_query: bool = False,
        current_sender_is_owner: bool = False,
    ) -> AutoSearchResult:
        """按权威公域门禁、0-Token 规则、能力预检与限频执行自动联网搜索，失败静默降级。"""
        # 1. 权威公域 fail-closed 复核（最高优先级）
        if _is_authoritative_public_scope(scope, channel_profile):
            return AutoSearchResult(triggered=False, skipped_reason="public_disabled")

        # 2. 总开关检查
        if not self._enabled:
            return AutoSearchResult(triggered=False, skipped_reason="disabled")

        # 3. 0-Token 确定性规则判定
        should_trigger, reason = should_trigger_auto_web_search(
            text,
            scope=scope,
            channel_profile=channel_profile,
            is_direct=is_direct,
            has_skill_mode=has_skill_mode,
            is_self_or_changelog_query=is_self_or_changelog_query,
        )
        if not should_trigger:
            return AutoSearchResult(triggered=False, skipped_reason=reason)

        query = " ".join(str(text or "").split()).strip()[:_MAX_QUERY_CHARS]
        if not query:
            return AutoSearchResult(triggered=False, skipped_reason="empty_or_command")

        # 4. 能力矩阵前置预检（纯 openai_compat 0 网络请求、0 告警静默降级）
        if not self.supports_web_search():
            return AutoSearchResult(
                triggered=False,
                query=query,
                skipped_reason="unsupported_capability",
            )

        # 5. 单会话冷却 + 本地日配额 + 并发防重原子预占
        sid = str(scope.session_id)
        acquired, skip_reason, timeout_seconds = self._try_acquire_session_slot(sid)
        if not acquired:
            return AutoSearchResult(
                triggered=False,
                query=query,
                skipped_reason=skip_reason,
            )

        effective_is_private = _is_effective_private_im(scope, channel_profile)
        try:
            raw_text = await asyncio.wait_for(
                self._llm.search_online(
                    query=query,
                    is_private=effective_is_private,
                    session_id=sid,
                    current_sender_is_owner=bool(current_sender_is_owner),
                    raw_context_mode=True,
                    timeout=timeout_seconds,
                ),
                timeout=timeout_seconds,
            )
        except TimeoutError:
            return AutoSearchResult(triggered=False, query=query, skipped_reason="timeout")
        except Exception:
            return AutoSearchResult(triggered=False, query=query, skipped_reason="error")
        finally:
            self._release_in_flight(sid)

        cleaned_result = str(raw_text or "").strip()
        if not cleaned_result:
            return AutoSearchResult(triggered=False, query=query, skipped_reason="empty_result")

        context_block = wrap_untrusted_external_block(
            AUTO_WEB_SEARCH_SOURCE_LABEL,
            cleaned_result,
            max_chars=self._max_context_chars,
        )
        if not context_block:
            return AutoSearchResult(triggered=False, query=query, skipped_reason="empty_result")

        return AutoSearchResult(
            triggered=True,
            context_block=context_block,
            query=query,
            skipped_reason="",
        )


__all__ = [
    "AUTO_WEB_SEARCH_SOURCE_LABEL",
    "AutoSearchResult",
    "AutoWebSearchCoordinator",
    "DEFAULT_AUTO_SEARCH_COOLDOWN_SECONDS",
    "DEFAULT_AUTO_SEARCH_DAILY_LIMIT",
    "DEFAULT_AUTO_SEARCH_MAX_CONTEXT_CHARS",
    "DEFAULT_AUTO_SEARCH_TIMEOUT_SECONDS",
    "should_trigger_auto_web_search",
]
