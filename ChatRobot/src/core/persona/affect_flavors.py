"""8 维正负双极拟真人类情绪味道层纯计算子内核（零 I/O、零 SQLite、显式 `now_ts`）。

工程职责与边界：
- 严格纯函数/不可变 DTO 设计：不依赖 SQLite、`BotBrain`、`config`、网络或系统墙钟；
- 仅服务于主人私聊第二层情绪味道（4 积极 + 4 消极，空状态即平静/中立）；
- 3 条声明式表驱动 `stage_schedule` 阶段链（`angry(owner)` 3h 退烧链 / `hurt_chain` 18h 委屈链 /
  正向余温链 4h）与单链互斥硬上限（`MAX_ACTIVE_FLAVORS = 2`, `MAX_ACTIVE_CHAINS = 1`）；
- `tanh` 软饱和、潮汐指数衰减、确定性硬 TTL、低置信度防撬动、中度生气互斥与退烧顺毛转化、
  感觉习惯化、告别闭合度，以及停机/OS 休眠离线空白只读消费护栏（绝不落盘 `offline_gap_detected`）；
- 台前复合自然短句渲染（<= 70 字、零数字/枚举/临床术语、`last_cue_id` 避重）、
  1–6 句私聊弹性篇幅、拆泡缩放与中度生气单泡直出、表情包情绪桶有界偏置，以及 `P1`/`P6` 静默让位。
"""

from __future__ import annotations

import json
import math
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal, Protocol, runtime_checkable

# ---------------------------------------------------------------------------
# 核心常量与硬不变量
# ---------------------------------------------------------------------------

AFFECT_SNAPSHOT_SCHEMA_VERSION: int = 1
MAX_AFFECT_JSON_BYTES: int = 8192

MAX_ACTIVE_FLAVORS: int = 2
MAX_ACTIVE_CHAINS: int = 1
MAX_AFFECT_CUE_CHARS: int = 70

INTENSITY_CLEAR_THRESHOLD: float = 0.15
HIGH_INTENSITY_THRESHOLD: float = 0.65
SECONDARY_COMPOSITE_MIN_INTENSITY: float = 0.35

ANGRY_OWNER_SINGLE_DELTA_CAP: float = 0.55
ANGRY_EXTERNAL_MAX_INTENSITY: float = 0.60
LOW_CONFIDENCE_THRESHOLD_DEFAULT: float = 0.60
LOW_CONFIDENCE_DELTA_CAP: float = 0.25
LOW_CONFIDENCE_TIDAL_MAX_INTENSITY: float = 0.60

HABITUATION_MIN_FACTOR: float = 0.25
HABITUATION_MAX_FACTOR: float = 1.0
HABITUATION_DECAY_MULTIPLIER: float = 0.72
HABITUATION_WINDOW_SECONDS_DEFAULT: int = 1200  # 20 min
HABITUATION_RECOVERY_TAU_SECONDS: float = 7200.0  # 2 h
HABITUATION_CLEANUP_THRESHOLD: float = 0.995

FAREWELL_REUNION_CLEAR_SECONDS: int = 4 * 3600  # 4 h
OWNER_LONG_MESSAGE_CHARS: int = 80

BUBBLE_DELAY_SCALE_FAST: float = 0.85
BUBBLE_DELAY_SCALE_CALM: float = 1.15
BUBBLE_DELAY_SCALE_DEFAULT: float = 1.0

YIELD_TONE_CUE_LEVELS: frozenset[str] = frozenset({"P1", "P6"})

TargetScope = Literal["owner", "external"]
DominantPolarity = Literal["neutral", "positive", "negative", "mixed"]


class FlavorKind(StrEnum):
    """情绪味道生命周期形态：瞬态潮汐 vs 表驱动阶段链。"""

    TIDAL = "tidal"
    CHAIN = "chain"


class FlavorPolarity(StrEnum):
    """情绪味道极性：积极 vs 消极。"""

    POSITIVE = "positive"
    NEGATIVE = "negative"


@runtime_checkable
class PrototypeMatchLike(Protocol):
    """与 `core.perception.similarity.PrototypeMatch` 结构兼容的轻量协议。"""

    @property
    def label(self) -> str: ...

    @property
    def score(self) -> float: ...

    @property
    def match_mode(self) -> str: ...


# ---------------------------------------------------------------------------
# 8 维定义与声明式表驱动阶段链
# ---------------------------------------------------------------------------

POSITIVE_FLAVOR_IDS: frozenset[str] = frozenset({"joy_smug", "warm_cozy", "flustered", "excited"})
NEGATIVE_FLAVOR_IDS: frozenset[str] = frozenset({"hurt_chain", "angry", "worried", "down_guilty"})
VALID_FLAVOR_IDS: frozenset[str] = POSITIVE_FLAVOR_IDS | NEGATIVE_FLAVOR_IDS
POSITIVE_CHAIN_ELIGIBLE_IDS: frozenset[str] = frozenset({"joy_smug", "warm_cozy", "excited"})

FLAVOR_POLARITY: Mapping[str, FlavorPolarity] = MappingProxyType(
    {
        "joy_smug": FlavorPolarity.POSITIVE,
        "warm_cozy": FlavorPolarity.POSITIVE,
        "flustered": FlavorPolarity.POSITIVE,
        "excited": FlavorPolarity.POSITIVE,
        "hurt_chain": FlavorPolarity.NEGATIVE,
        "angry": FlavorPolarity.NEGATIVE,
        "worried": FlavorPolarity.NEGATIVE,
        "down_guilty": FlavorPolarity.NEGATIVE,
    }
)

FLAVOR_LABELS_ZH: Mapping[str, str] = MappingProxyType(
    {
        "joy_smug": "开心 / 小得意",
        "warm_cozy": "安心 / 亲近依赖",
        "flustered": "害羞 / 心动嘴硬",
        "excited": "兴奋 / 期待分享",
        "hurt_chain": "委屈 / 挂念",
        "angry": "气鼓鼓 / 认真生气",
        "worried": "不安 / 担心",
        "down_guilty": "失落 / 愧疚",
    }
)


@dataclass(frozen=True)
class StageSpec:
    """单个阶段链时间窗定义（左闭右开 `[start_offset_sec, end_offset_sec)`）。"""

    stage: str
    start_offset_sec: int
    end_offset_sec: int


@dataclass(frozen=True)
class ChainSpec:
    """声明式表驱动阶段链规格（3 条链共享统一推进器，零链名特判分支）。"""

    chain_id: str
    total_ttl_sec: int
    cooldown_sec: int
    priority: int
    stages: tuple[StageSpec, ...]
    tau_seconds: float = 7200.0

    def resolve_stage(self, elapsed_sec: int) -> str | None:
        """按经过秒数查表返回当前阶段；达到或超过 `total_ttl_sec` 返回 `None`。"""
        sec = max(0, int(elapsed_sec))
        if sec >= self.total_ttl_sec:
            return None
        for spec in self.stages:
            if spec.start_offset_sec <= sec < spec.end_offset_sec:
                return spec.stage
        return None

    def stage_start_offset(self, stage: str) -> int:
        """按阶段名查表返回该阶段的起始偏移秒数；未命中时返回 0。"""
        for spec in self.stages:
            if spec.stage == stage:
                return spec.start_offset_sec
        return 0


@dataclass(frozen=True)
class TidalSpec:
    """潮汐型情绪规格表项。"""

    ttl_sec: int
    tau_sec: float
    cooldown_sec: int
    default_stage: str = "active"


CHAIN_ID_ANGRY_OWNER: str = "angry_owner_cooling"
CHAIN_ID_HURT: str = "hurt_chain"
CHAIN_ID_POSITIVE_AFTERGLOW: str = "positive_afterglow"

CHAIN_SPECS: Mapping[str, ChainSpec] = MappingProxyType(
    {
        CHAIN_ID_ANGRY_OWNER: ChainSpec(
            chain_id=CHAIN_ID_ANGRY_OWNER,
            total_ttl_sec=3 * 3600,
            cooldown_sec=120 * 60,
            priority=3,
            stages=(
                StageSpec(stage="moderate", start_offset_sec=0, end_offset_sec=90 * 60),
                StageSpec(stage="cooling", start_offset_sec=90 * 60, end_offset_sec=3 * 3600),
            ),
            tau_seconds=7200.0,
        ),
        CHAIN_ID_HURT: ChainSpec(
            chain_id=CHAIN_ID_HURT,
            total_ttl_sec=18 * 3600,
            cooldown_sec=6 * 3600,
            priority=2,
            stages=(
                StageSpec(stage="hurt", start_offset_sec=0, end_offset_sec=4 * 3600),
                StageSpec(stage="softened", start_offset_sec=4 * 3600, end_offset_sec=10 * 3600),
                StageSpec(stage="longing", start_offset_sec=10 * 3600, end_offset_sec=18 * 3600),
            ),
            tau_seconds=28800.0,
        ),
        CHAIN_ID_POSITIVE_AFTERGLOW: ChainSpec(
            chain_id=CHAIN_ID_POSITIVE_AFTERGLOW,
            total_ttl_sec=4 * 3600,
            cooldown_sec=90 * 60,
            priority=1,
            stages=(
                StageSpec(stage="peak", start_offset_sec=0, end_offset_sec=45 * 60),
                StageSpec(stage="afterglow", start_offset_sec=45 * 60, end_offset_sec=4 * 3600),
            ),
            tau_seconds=9600.0,
        ),
    }
)

TIDAL_SPECS: Mapping[str, TidalSpec] = MappingProxyType(
    {
        "joy_smug": TidalSpec(ttl_sec=30 * 60, tau_sec=950.0, cooldown_sec=60 * 60),
        "warm_cozy": TidalSpec(ttl_sec=60 * 60, tau_sec=1900.0, cooldown_sec=90 * 60),
        "flustered": TidalSpec(ttl_sec=25 * 60, tau_sec=800.0, cooldown_sec=60 * 60),
        "excited": TidalSpec(ttl_sec=45 * 60, tau_sec=1420.0, cooldown_sec=60 * 60),
        "angry": TidalSpec(
            ttl_sec=30 * 60, tau_sec=950.0, cooldown_sec=120 * 60, default_stage="mild"
        ),
        "worried_mild": TidalSpec(
            ttl_sec=45 * 60, tau_sec=1420.0, cooldown_sec=120 * 60, default_stage="mild"
        ),
        "worried_heavy": TidalSpec(
            ttl_sec=90 * 60, tau_sec=2850.0, cooldown_sec=120 * 60, default_stage="heavy"
        ),
        "down_guilty_guilt": TidalSpec(
            ttl_sec=40 * 60, tau_sec=1260.0, cooldown_sec=120 * 60, default_stage="guilt"
        ),
        "down_guilty_loss": TidalSpec(
            ttl_sec=90 * 60, tau_sec=2850.0, cooldown_sec=120 * 60, default_stage="loss"
        ),
    }
)


def resolve_chain_spec(flavor_id: str, target_scope: TargetScope = "owner") -> ChainSpec | None:
    """按 `(flavor_id, target_scope)` 查表返回对应的声明式 `ChainSpec`。"""
    if flavor_id == "angry" and target_scope == "owner":
        return CHAIN_SPECS[CHAIN_ID_ANGRY_OWNER]
    if flavor_id == "hurt_chain":
        return CHAIN_SPECS[CHAIN_ID_HURT]
    if flavor_id in POSITIVE_CHAIN_ELIGIBLE_IDS:
        return CHAIN_SPECS[CHAIN_ID_POSITIVE_AFTERGLOW]
    return None


def _resolve_tidal_spec(
    flavor_id: str,
    *,
    intensity: float,
    branch_hint: str = "",
) -> TidalSpec:
    if flavor_id == "worried":
        if intensity >= HIGH_INTENSITY_THRESHOLD or branch_hint == "heavy":
            return TIDAL_SPECS["worried_heavy"]
        return TIDAL_SPECS["worried_mild"]
    if flavor_id == "down_guilty":
        if branch_hint == "loss":
            return TIDAL_SPECS["down_guilty_loss"]
        return TIDAL_SPECS["down_guilty_guilt"]
    return TIDAL_SPECS.get(flavor_id, TIDAL_SPECS["joy_smug"])


# ---------------------------------------------------------------------------
# 核心不可变 DTO
# ---------------------------------------------------------------------------


def _clamp_float(val: float, lo: float, hi: float) -> float:
    if not math.isfinite(val):
        return lo
    return max(lo, min(hi, float(val)))


@dataclass(frozen=True)
class ActiveFlavor:
    """单条活跃情绪味道状态（严格不可变，内部 `intensity` 绝不透出到 Prompt）。"""

    flavor_id: str
    kind: FlavorKind
    polarity: FlavorPolarity
    stage: str
    target_scope: TargetScope = "owner"
    started_at: int = 0
    updated_at: int = 0
    expires_at: int = 0
    tau_seconds: float = 950.0
    intensity: float = 0.5

    def __post_init__(self) -> None:
        if self.flavor_id not in VALID_FLAVOR_IDS:
            raise ValueError(f"unsupported flavor_id: {self.flavor_id!r}")
        scope: TargetScope = "external" if self.target_scope == "external" else "owner"
        object.__setattr__(self, "kind", FlavorKind(self.kind))
        object.__setattr__(self, "polarity", FLAVOR_POLARITY[self.flavor_id])
        object.__setattr__(self, "stage", str(self.stage or "active").strip() or "active")
        object.__setattr__(self, "target_scope", scope)
        object.__setattr__(self, "started_at", max(0, int(self.started_at)))
        object.__setattr__(self, "updated_at", max(0, int(self.updated_at)))
        object.__setattr__(self, "expires_at", max(0, int(self.expires_at)))
        tau = float(self.tau_seconds)
        object.__setattr__(self, "tau_seconds", tau if math.isfinite(tau) and tau > 0.0 else 950.0)
        object.__setattr__(self, "intensity", _clamp_float(float(self.intensity), 0.0, 1.0))


@dataclass(frozen=True)
class FlavorStateSnapshot:
    """持久化于 `global_state.affect_flavors_json` 的 8 维情绪状态快照。

    注意：`offline_gap_detected` 是由 `LifecycleRuntimeState` 每轮注入的只读事实，
    严禁在本快照中持久化或序列化到 `affect_flavors_json`。
    """

    active: tuple[ActiveFlavor, ...] = ()
    cooldowns: tuple[tuple[str, int], ...] = ()
    habituation: tuple[tuple[str, float, int], ...] = ()
    last_turn_closed_cleanly: bool = False
    last_closed_at: int = 0
    silence_anchor_ts: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "active", tuple(self.active))
        object.__setattr__(
            self,
            "cooldowns",
            tuple((str(k), max(0, int(v))) for k, v in self.cooldowns if str(k)),
        )
        object.__setattr__(
            self,
            "habituation",
            tuple(
                (
                    str(fid),
                    _clamp_float(float(factor), HABITUATION_MIN_FACTOR, HABITUATION_MAX_FACTOR),
                    max(0, int(ts)),
                )
                for fid, factor, ts in self.habituation
                if str(fid) in VALID_FLAVOR_IDS
            ),
        )
        object.__setattr__(self, "last_turn_closed_cleanly", bool(self.last_turn_closed_cleanly))
        object.__setattr__(self, "last_closed_at", max(0, int(self.last_closed_at)))
        object.__setattr__(self, "silence_anchor_ts", max(0, int(self.silence_anchor_ts)))


@dataclass(frozen=True)
class AffectStimulus:
    """单条情绪归因刺激信号。"""

    flavor_id: str
    delta: float
    target_scope: TargetScope = "owner"
    confidence: float = 1.0
    source: str = "rule"
    is_soothing: bool = False
    is_sincere_apology: bool = False
    branch_hint: str = ""

    def __post_init__(self) -> None:
        scope: TargetScope = "external" if self.target_scope == "external" else "owner"
        object.__setattr__(self, "flavor_id", str(self.flavor_id or "").strip())
        object.__setattr__(self, "delta", _clamp_float(float(self.delta), 0.0, 2.0))
        object.__setattr__(self, "target_scope", scope)
        object.__setattr__(self, "confidence", _clamp_float(float(self.confidence), 0.0, 1.0))
        object.__setattr__(self, "source", str(self.source or "rule").strip() or "rule")
        object.__setattr__(self, "is_soothing", bool(self.is_soothing))
        object.__setattr__(self, "is_sincere_apology", bool(self.is_sincere_apology))
        object.__setattr__(self, "branch_hint", str(self.branch_hint or "").strip())


@dataclass(frozen=True)
class AffectExpressionBundle:
    """面向 `ExpressionPlanner` 的只读情绪表达渲染包（仅主人私聊生效）。"""

    affect_cue: str = ""
    cue_id: str = ""
    length_guidance: str = ""
    max_output_tokens: int = 0
    bubble_delay_scale: float = BUBBLE_DELAY_SCALE_DEFAULT
    affect_disables_split: bool = False
    sticker_bucket_bias: tuple[tuple[str, float], ...] = ()
    yielded_reason: str = ""


@dataclass(frozen=True)
class AffectReadonlySummary:
    """面向主人私聊看板与 `v0.7.6` 泛化预期 / DMN 的脱敏只读情绪摘要。"""

    enabled: bool
    has_active: bool
    dominant_polarity: DominantPolarity
    is_moderate_negative: bool
    active_items: tuple[Mapping[str, Any], ...]
    last_turn_closed_cleanly: bool
    offline_gap_detected: bool


# ---------------------------------------------------------------------------
# 告别闭合度检测（0-Token 确定性规则）
# ---------------------------------------------------------------------------

_FAREWELL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:晚安|安安|先睡了|去睡了|去睡觉|准备睡|睡觉去|早点睡|明早聊|明天聊|明天见|改天聊|回头聊|下次聊|有空再聊)"
    ),
    re.compile(
        r"(?:先忙了|先去忙|去忙了|忙去了|先下了|下了哈|离线了|先走了|去上班了|去上课了|去洗澡了)"
    ),
    re.compile(r"(?:拜拜|再见|886|bye\b|good\s*night\b|goodnight\b)", re.IGNORECASE),
)

_FAREWELL_NEGATION_RE: re.Pattern[str] = re.compile(
    r"(?:不想和你聊|不想理你|别找我|别发消息|滚|懒得理你|不想跟你说|以后别)"
)


def detect_farewell_closure(text: str) -> bool:
    """判断主人私聊发言是否为自然道别/收尾（区别于半途断线或生硬拒聊）。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if _FAREWELL_NEGATION_RE.search(cleaned):
        return False
    return any(pattern.search(cleaned) for pattern in _FAREWELL_PATTERNS)


# ---------------------------------------------------------------------------
# 状态机纯计算：时间推进、习惯化、饱和、互斥与刺激应用
# ---------------------------------------------------------------------------


def _is_moderate_angry_owner(flavor: ActiveFlavor) -> bool:
    return (
        flavor.flavor_id == "angry"
        and flavor.target_scope == "owner"
        and flavor.stage == "moderate"
    )


def _is_cooling_angry_owner(flavor: ActiveFlavor) -> bool:
    return (
        flavor.flavor_id == "angry" and flavor.target_scope == "owner" and flavor.stage == "cooling"
    )


def _is_mild_angry_owner(flavor: ActiveFlavor) -> bool:
    return (
        flavor.flavor_id == "angry"
        and flavor.target_scope == "owner"
        and flavor.kind is FlavorKind.TIDAL
    )


def _chain_priority_for(flavor: ActiveFlavor) -> int:
    if flavor.kind is not FlavorKind.CHAIN:
        return 0
    spec = resolve_chain_spec(flavor.flavor_id, flavor.target_scope)
    return spec.priority if spec is not None else 0


def _sort_and_trim_active(items: Sequence[ActiveFlavor]) -> tuple[ActiveFlavor, ...]:
    """强制执行全部活跃槽位不变式：中度生气排斥积极、单链互斥 <= 1、总数 <= 2。"""
    if not items:
        return ()

    # 1. 去重：同一 (flavor_id, target_scope) 仅保留强度更高 / 更新更晚者
    deduped: dict[tuple[str, str], ActiveFlavor] = {}
    for item in items:
        key = (item.flavor_id, item.target_scope)
        prev = deduped.get(key)
        if prev is None or (item.kind is FlavorKind.CHAIN and prev.kind is not FlavorKind.CHAIN):
            deduped[key] = item
        elif prev.kind is item.kind and (item.intensity, item.updated_at) >= (
            prev.intensity,
            prev.updated_at,
        ):
            deduped[key] = item
    working = list(deduped.values())

    # 2. 中度 angry(owner) 强制清除所有积极味道
    has_moderate_angry = any(_is_moderate_angry_owner(f) for f in working)
    if has_moderate_angry:
        working = [f for f in working if f.polarity is not FlavorPolarity.POSITIVE]

    # 3. 单链互斥硬约束：同时活跃 FlavorKind.CHAIN 至多 1 条（按 priority 仲裁）
    chains = [f for f in working if f.kind is FlavorKind.CHAIN]
    if len(chains) > MAX_ACTIVE_CHAINS:
        chains.sort(
            key=lambda f: (_chain_priority_for(f), f.intensity, f.updated_at, f.flavor_id),
            reverse=True,
        )
        winner = chains[0]
        kept: list[ActiveFlavor] = []
        for item in working:
            if item.kind is not FlavorKind.CHAIN or item is winner:
                kept.append(item)
            elif item.flavor_id in POSITIVE_CHAIN_ELIGIBLE_IDS and not has_moderate_angry:
                # 低优先正向余温链退回普通潮汐，不占用链槽位
                tspec = _resolve_tidal_spec(item.flavor_id, intensity=item.intensity)
                kept.append(
                    replace(
                        item,
                        kind=FlavorKind.TIDAL,
                        stage=tspec.default_stage,
                        tau_seconds=tspec.tau_sec,
                        expires_at=min(item.expires_at, item.updated_at + tspec.ttl_sec),
                    )
                )
        working = kept

    # 4. 截断至 MAX_ACTIVE_FLAVORS=2：优先保留已仲裁胜出的唯一阶段链，剩余槽位按强度填满潮汐
    surviving_chains = [f for f in working if f.kind is FlavorKind.CHAIN]
    surviving_tidals = [f for f in working if f.kind is not FlavorKind.CHAIN]
    surviving_tidals.sort(
        key=lambda f: (round(f.intensity, 6), f.updated_at, f.flavor_id),
        reverse=True,
    )
    remaining_slots = max(0, MAX_ACTIVE_FLAVORS - len(surviving_chains))
    selected = surviving_chains[:MAX_ACTIVE_FLAVORS] + surviving_tidals[:remaining_slots]

    # 5. 确定性排序：中度生气置顶，其余按强度、链优先、更新时间排序
    selected.sort(
        key=lambda f: (
            1 if _is_moderate_angry_owner(f) else 0,
            round(f.intensity, 6),
            _chain_priority_for(f),
            f.updated_at,
            f.flavor_id,
        ),
        reverse=True,
    )
    return tuple(selected[:MAX_ACTIVE_FLAVORS])


def _recover_habituation(
    entries: Sequence[tuple[str, float, int]],
    now_ts: int,
    *,
    habituation_window_seconds: int = HABITUATION_WINDOW_SECONDS_DEFAULT,
) -> dict[str, tuple[float, int]]:
    hab_window = max(60, int(habituation_window_seconds))
    recovered: dict[str, tuple[float, int]] = {}
    for fid, factor, updated_at in entries:
        if fid not in VALID_FLAVOR_IDS:
            continue
        dt = max(0, int(now_ts) - int(updated_at))
        h_new = 1.0 - (1.0 - float(factor)) * math.exp(-dt / HABITUATION_RECOVERY_TAU_SECONDS)
        h_clamped = _clamp_float(h_new, HABITUATION_MIN_FACTOR, HABITUATION_MAX_FACTOR)
        if h_clamped < HABITUATION_CLEANUP_THRESHOLD:
            recovered[fid] = (h_clamped, int(updated_at))
        elif dt <= hab_window:
            # 窗内首次刺激记录保留时间戳，确保第二次命中窗内可触发递减
            recovered[fid] = (HABITUATION_MAX_FACTOR, int(updated_at))
    return recovered


def advance_flavors(
    snapshot: FlavorStateSnapshot,
    now_ts: int,
    *,
    offline_gap_detected: bool = False,
    is_owner_reunion: bool = False,
    habituation_window_seconds: int = HABITUATION_WINDOW_SECONDS_DEFAULT,
) -> FlavorStateSnapshot:
    """按显式 `now_ts` 推进潮汐指数衰减、3 条表驱动阶段链跃迁、硬 TTL 归零与习惯化恢复。

    停机 / OS 休眠离线空白护栏：
    - `offline_gap_detected` 为本轮只读事实（由 `LifecycleRuntimeState` 注入），绝不落盘；
    - 命中离线空白段时，既有活跃情绪按真实墙钟正常衰减/过期，同时重置 `silence_anchor_ts = now_ts`，
      避免空白时长被计入主人冷落或超时未回复判定。
    """
    ts = max(0, int(now_ts))
    cooldowns: dict[str, int] = {
        key: until_ts for key, until_ts in snapshot.cooldowns if until_ts > ts
    }
    hab_map = _recover_habituation(
        snapshot.habituation,
        ts,
        habituation_window_seconds=habituation_window_seconds,
    )

    next_active: list[ActiveFlavor] = []
    for flavor in snapshot.active:
        dt = max(0, ts - flavor.updated_at)

        if flavor.kind is FlavorKind.CHAIN:
            spec = resolve_chain_spec(flavor.flavor_id, flavor.target_scope)
            if spec is None or ts >= flavor.expires_at:
                if spec is not None:
                    cd_until = flavor.expires_at + spec.cooldown_sec
                    if cd_until > ts:
                        cooldowns[spec.chain_id] = max(cooldowns.get(spec.chain_id, 0), cd_until)
                continue

            elapsed = max(0, ts - flavor.started_at)
            new_stage = spec.resolve_stage(elapsed)
            if new_stage is None:
                cd_until = flavor.expires_at + spec.cooldown_sec
                if cd_until > ts:
                    cooldowns[spec.chain_id] = max(cooldowns.get(spec.chain_id, 0), cd_until)
                continue

            # 链内强度随时间缓降但不早于硬 TTL 归零（退烧段降至中度线以下自然解除互斥）
            decayed = flavor.intensity * math.exp(-dt / max(1.0, flavor.tau_seconds))
            if new_stage == "cooling":
                decayed = min(decayed, HIGH_INTENSITY_THRESHOLD - 0.10)
            floored = max(0.25, decayed)
            next_active.append(
                replace(
                    flavor,
                    stage=new_stage,
                    updated_at=ts,
                    intensity=floored,
                )
            )
            continue

        # TIDAL 潮汐型：确定性硬 TTL + 指数衰减 + < 0.15 清除
        if ts >= flavor.expires_at:
            continue
        decayed_tidal = flavor.intensity * math.exp(-dt / max(1.0, flavor.tau_seconds))
        if decayed_tidal < INTENSITY_CLEAR_THRESHOLD:
            continue
        next_active.append(
            replace(
                flavor,
                updated_at=ts,
                intensity=decayed_tidal,
            )
        )

    last_closed_cleanly = snapshot.last_turn_closed_cleanly
    last_closed_at = snapshot.last_closed_at
    if (
        is_owner_reunion
        and last_closed_cleanly
        and last_closed_at > 0
        and (ts - last_closed_at) >= FAREWELL_REUNION_CLEAR_SECONDS
    ):
        # 正常道别后隔夜（>= 4h）重逢：自然清零昨日浅层潮汐残余并复位闭合标记
        next_active = [f for f in next_active if f.kind is not FlavorKind.TIDAL]
        last_closed_cleanly = False

    silence_anchor_ts = snapshot.silence_anchor_ts
    if offline_gap_detected or silence_anchor_ts <= 0:
        silence_anchor_ts = ts

    return FlavorStateSnapshot(
        active=_sort_and_trim_active(next_active),
        cooldowns=tuple(sorted(cooldowns.items())),
        habituation=tuple((fid, vals[0], vals[1]) for fid, vals in sorted(hab_map.items())),
        last_turn_closed_cleanly=last_closed_cleanly,
        last_closed_at=last_closed_at,
        silence_anchor_ts=silence_anchor_ts,
    )


def _find_active_index(
    active: list[ActiveFlavor],
    flavor_id: str,
    target_scope: TargetScope | None = None,
) -> int | None:
    for idx, item in enumerate(active):
        if item.flavor_id == flavor_id and (
            target_scope is None or item.target_scope == target_scope
        ):
            return idx
    return None


def _shift_chain_to_stage(
    item: ActiveFlavor,
    spec: ChainSpec,
    target_stage: str,
    *,
    now_ts: int,
    intensity: float,
) -> ActiveFlavor:
    """按声明式 `ChainSpec` 提前推进链条至目标阶段，同步回移 `started_at` 防止后续 `advance_flavors` 回退。"""
    offset_sec = spec.stage_start_offset(target_stage)
    new_started_at = min(item.started_at, max(0, int(now_ts) - offset_sec))
    new_expires_at = min(item.expires_at, new_started_at + spec.total_ttl_sec)
    return replace(
        item,
        stage=target_stage,
        intensity=intensity,
        started_at=new_started_at,
        updated_at=int(now_ts),
        expires_at=new_expires_at,
    )


def _apply_resolution_signals(
    active: list[ActiveFlavor],
    stimulus: AffectStimulus,
    *,
    now_ts: int,
    low_confidence: bool,
) -> list[ActiveFlavor]:
    """处理顺毛、真诚道歉、报平安及暖回应引发的主动消解/转化路径。"""
    updated = list(active)
    bonus_flavors: list[ActiveFlavor] = []

    is_warm_or_positive = (
        stimulus.is_soothing
        or stimulus.is_sincere_apology
        or stimulus.flavor_id in POSITIVE_FLAVOR_IDS
        or stimulus.source == "feed"
    )

    for idx in range(len(updated) - 1, -1, -1):
        item = updated[idx]

        # 1. 中度 angry(owner)：普通顺毛无效，仅高置信度真诚道歉可压低/转退烧
        if _is_moderate_angry_owner(item):
            if stimulus.is_sincere_apology and not low_confidence:
                lowered = item.intensity * 0.52
                if lowered < INTENSITY_CLEAR_THRESHOLD:
                    updated.pop(idx)
                else:
                    spec = CHAIN_SPECS[CHAIN_ID_ANGRY_OWNER]
                    updated[idx] = _shift_chain_to_stage(
                        item,
                        spec,
                        "cooling",
                        now_ts=now_ts,
                        intensity=min(lowered, HIGH_INTENSITY_THRESHOLD - 0.12),
                    )
            continue

        # 2. 轻度 angry(owner) 或 cooling 退烧段：顺毛/道歉/暖搭话可消解或转为 flustered / warm_cozy
        if _is_mild_angry_owner(item) or _is_cooling_angry_owner(item):
            if stimulus.is_soothing or stimulus.is_sincere_apology:
                updated.pop(idx)
                if not low_confidence:
                    target_fid = "flustered" if stimulus.is_soothing else "warm_cozy"
                    tspec = _resolve_tidal_spec(target_fid, intensity=0.42)
                    bonus_flavors.append(
                        ActiveFlavor(
                            flavor_id=target_fid,
                            kind=FlavorKind.TIDAL,
                            polarity=FlavorPolarity.POSITIVE,
                            stage=tspec.default_stage,
                            target_scope="owner",
                            started_at=now_ts,
                            updated_at=now_ts,
                            expires_at=now_ts + tspec.ttl_sec,
                            tau_seconds=tspec.tau_sec,
                            intensity=0.42,
                        )
                    )
            continue

        # 3. hurt_chain：softened/longing 任意暖回应/顺毛即消解；hurt 初段需安抚/投喂/道歉显著压低
        # 低置信度信号严禁变动或消解长周期阶段链
        if item.flavor_id == "hurt_chain":
            if low_confidence:
                continue
            if item.stage in {"softened", "longing"} and is_warm_or_positive:
                updated.pop(idx)
                tspec = _resolve_tidal_spec("warm_cozy", intensity=0.35)
                bonus_flavors.append(
                    ActiveFlavor(
                        flavor_id="warm_cozy",
                        kind=FlavorKind.TIDAL,
                        polarity=FlavorPolarity.POSITIVE,
                        stage=tspec.default_stage,
                        target_scope="owner",
                        started_at=now_ts,
                        updated_at=now_ts,
                        expires_at=now_ts + tspec.ttl_sec,
                        tau_seconds=tspec.tau_sec,
                        intensity=0.35,
                    )
                )
            elif item.stage == "hurt" and (
                stimulus.is_soothing or stimulus.is_sincere_apology or stimulus.source == "feed"
            ):
                if stimulus.is_sincere_apology:
                    updated.pop(idx)
                else:
                    lowered = item.intensity * 0.50
                    if lowered < 0.25:
                        updated.pop(idx)
                    else:
                        spec = CHAIN_SPECS[CHAIN_ID_HURT]
                        updated[idx] = _shift_chain_to_stage(
                            item,
                            spec,
                            "softened",
                            now_ts=now_ts,
                            intensity=lowered,
                        )
            continue

        # 4. worried：主人报平安或安抚立即消解并可轻转 warm_cozy
        if item.flavor_id == "worried" and (
            stimulus.branch_hint == "reassurance" or stimulus.is_soothing
        ):
            updated.pop(idx)
            tspec = _resolve_tidal_spec("warm_cozy", intensity=0.36)
            bonus_flavors.append(
                ActiveFlavor(
                    flavor_id="warm_cozy",
                    kind=FlavorKind.TIDAL,
                    polarity=FlavorPolarity.POSITIVE,
                    stage=tspec.default_stage,
                    target_scope="owner",
                    started_at=now_ts,
                    updated_at=now_ts,
                    expires_at=now_ts + tspec.ttl_sec,
                    tau_seconds=tspec.tau_sec,
                    intensity=0.36,
                )
            )
            continue

        # 5. down_guilty：主人接住话题/表示没关系立即消解
        if item.flavor_id == "down_guilty" and (
            stimulus.branch_hint == "reassurance" or stimulus.is_soothing
        ):
            updated.pop(idx)
            continue

    if any(_is_moderate_angry_owner(f) for f in updated):
        updated = [f for f in updated if f.polarity is not FlavorPolarity.POSITIVE]
        bonus_flavors = [f for f in bonus_flavors if f.polarity is not FlavorPolarity.POSITIVE]
    updated.extend(bonus_flavors)
    return updated


def apply_affect_stimuli(
    snapshot: FlavorStateSnapshot,
    stimuli: Sequence[AffectStimulus],
    *,
    now_ts: int,
    in_sleep_hours: bool = False,
    offline_gap_detected: bool = False,
    habituation_window_seconds: int = HABITUATION_WINDOW_SECONDS_DEFAULT,
    low_confidence_threshold: float = LOW_CONFIDENCE_THRESHOLD_DEFAULT,
    owner_message_text: str = "",
    is_owner_turn: bool = True,
) -> FlavorStateSnapshot:
    """推进时间并将一组归因刺激应用到 8 维情绪状态快照（纯函数）。"""
    ts = max(0, int(now_ts))
    hab_window = max(60, int(habituation_window_seconds))
    low_conf_thr = _clamp_float(float(low_confidence_threshold), 0.10, 0.95)

    # 1. 先按墙钟推进衰减、链跃迁、硬 TTL、隔夜道别清零与离线空白锚点刷新
    advanced = advance_flavors(
        snapshot,
        ts,
        offline_gap_detected=offline_gap_detected,
        is_owner_reunion=is_owner_turn,
        habituation_window_seconds=hab_window,
    )

    active: list[ActiveFlavor] = list(advanced.active)
    cooldowns: dict[str, int] = dict(advanced.cooldowns)
    hab_map: dict[str, tuple[float, int]] = {
        fid: (factor, updated_at) for fid, factor, updated_at in advanced.habituation
    }

    last_closed_cleanly = advanced.last_turn_closed_cleanly
    last_closed_at = advanced.last_closed_at
    silence_anchor_ts = advanced.silence_anchor_ts

    # 2. 更新告别闭合度与静默计时起点
    if is_owner_turn:
        silence_anchor_ts = ts
        if owner_message_text:
            if detect_farewell_closure(owner_message_text):
                last_closed_cleanly = True
                last_closed_at = ts
            else:
                last_closed_cleanly = False

    # 3. 逐条应用刺激
    for stimulus in stimuli:
        fid = stimulus.flavor_id
        if fid not in VALID_FLAVOR_IDS:
            continue

        is_low_conf = stimulus.confidence < low_conf_thr

        # 3a. 休眠时段 / 离线空白 / 正常告别闭合：严禁新触发 hurt_chain 或 down_guilty(loss)
        is_silence_negative = fid == "hurt_chain" or (
            fid == "down_guilty" and stimulus.branch_hint == "loss"
        )
        if is_silence_negative:
            if offline_gap_detected:
                continue
            if stimulus.source == "silence" and (in_sleep_hours or last_closed_cleanly):
                continue

        # 3b. 先执行顺毛 / 道歉 / 报平安 / 暖回应消解转化
        active = _apply_resolution_signals(
            active,
            stimulus,
            now_ts=ts,
            low_confidence=is_low_conf,
        )

        # 中度 angry(owner) 激活时，拒绝一切新积极刺激（冷却/道歉除外，已在上面处理）
        has_moderate_angry = any(_is_moderate_angry_owner(f) for f in active)
        if has_moderate_angry and FLAVOR_POLARITY[fid] is FlavorPolarity.POSITIVE:
            continue

        if stimulus.delta <= 0.0:
            continue

        # 3c. 规则单次上限：angry(owner) 单次普通刺激 <= 0.55
        raw_delta = stimulus.delta
        if fid == "angry" and stimulus.target_scope == "owner":
            raw_delta = min(raw_delta, ANGRY_OWNER_SINGLE_DELTA_CAP)

        # 3d. 感觉习惯化：短窗内重复刺激按 h 递减并刷新记录
        prev_hab = hab_map.get(fid)
        if prev_hab is None:
            current_h = HABITUATION_MAX_FACTOR
            hab_map[fid] = (HABITUATION_MAX_FACTOR, ts)
        else:
            prev_h, prev_hab_ts = prev_hab
            if (ts - prev_hab_ts) <= hab_window:
                current_h = _clamp_float(
                    prev_h * HABITUATION_DECAY_MULTIPLIER,
                    HABITUATION_MIN_FACTOR,
                    HABITUATION_MAX_FACTOR,
                )
            else:
                current_h = prev_h
            hab_map[fid] = (current_h, ts)

        eff_delta = raw_delta * current_h

        # 3e. 低置信度护栏：缩放增量上限 <= 0.25 且严禁触发/升级任何阶段链
        if is_low_conf:
            eff_delta = min(eff_delta * max(0.2, stimulus.confidence), LOW_CONFIDENCE_DELTA_CAP)
            if fid == "hurt_chain":
                continue

        # 3f. 查找现有同味道槽位并应用 tanh 软饱和
        existing_idx = _find_active_index(active, fid, stimulus.target_scope)
        existing = active[existing_idx] if existing_idx is not None else None
        base_intensity = existing.intensity if existing is not None else 0.0
        new_intensity = math.tanh(base_intensity + eff_delta)

        # 对外 angry 锁定轻度 30m；低置信度禁止跨过高强/链门槛
        if fid == "angry" and stimulus.target_scope == "external":
            new_intensity = min(new_intensity, ANGRY_EXTERNAL_MAX_INTENSITY)
        if is_low_conf:
            new_intensity = min(new_intensity, LOW_CONFIDENCE_TIDAL_MAX_INTENSITY)

        if new_intensity < INTENSITY_CLEAR_THRESHOLD:
            continue

        # 3g. 判定是否进入/保持表驱动阶段链
        chain_spec = resolve_chain_spec(fid, stimulus.target_scope)
        wants_chain = False
        if chain_spec is not None and not is_low_conf:
            if fid == "hurt_chain":
                wants_chain = True
            elif existing is not None and existing.kind is FlavorKind.CHAIN:
                wants_chain = True
            elif new_intensity >= HIGH_INTENSITY_THRESHOLD:
                wants_chain = True

        # 冷却检查：链条冷却期禁止新开启该链
        if wants_chain and chain_spec is not None:
            in_chain_cooldown = cooldowns.get(chain_spec.chain_id, 0) > ts
            if in_chain_cooldown and (existing is None or existing.kind is not FlavorKind.CHAIN):
                if fid == "hurt_chain":
                    continue
                wants_chain = False

        # 单链互斥优先仲裁（进入新链前检查是否被现有更高优先链压制）
        if wants_chain and chain_spec is not None:
            other_chains = [
                f
                for f in active
                if f.kind is FlavorKind.CHAIN
                and not (f.flavor_id == fid and f.target_scope == stimulus.target_scope)
            ]
            if other_chains:
                highest_other_prio = max(_chain_priority_for(f) for f in other_chains)
                if chain_spec.priority <= highest_other_prio:
                    if fid == "hurt_chain":
                        # 存在更高优先链（中度生气）时，不允许双链并存
                        continue
                    wants_chain = False

        # 3h. 构建新 ActiveFlavor
        if wants_chain and chain_spec is not None:
            if existing is not None and existing.kind is FlavorKind.CHAIN:
                started_at = existing.started_at
                expires_at = existing.expires_at
                stage = chain_spec.resolve_stage(ts - started_at) or existing.stage
            else:
                started_at = ts
                expires_at = ts + chain_spec.total_ttl_sec
                stage = chain_spec.resolve_stage(0) or chain_spec.stages[0].stage

            new_flavor = ActiveFlavor(
                flavor_id=fid,
                kind=FlavorKind.CHAIN,
                polarity=FLAVOR_POLARITY[fid],
                stage=stage,
                target_scope=stimulus.target_scope,
                started_at=started_at,
                updated_at=ts,
                expires_at=expires_at,
                tau_seconds=chain_spec.tau_seconds,
                intensity=new_intensity,
            )
        else:
            tspec = _resolve_tidal_spec(
                fid,
                intensity=new_intensity,
                branch_hint=stimulus.branch_hint,
            )
            stage = tspec.default_stage
            if (
                existing is not None
                and existing.flavor_id == "down_guilty"
                and not stimulus.branch_hint
            ):
                stage = existing.stage
                tspec = _resolve_tidal_spec(fid, intensity=new_intensity, branch_hint=stage)
            new_flavor = ActiveFlavor(
                flavor_id=fid,
                kind=FlavorKind.TIDAL,
                polarity=FLAVOR_POLARITY[fid],
                stage=stage,
                target_scope=stimulus.target_scope,
                started_at=existing.started_at if existing is not None else ts,
                updated_at=ts,
                expires_at=ts + tspec.ttl_sec,
                tau_seconds=tspec.tau_sec,
                intensity=new_intensity,
            )

        if existing_idx is not None:
            active[existing_idx] = new_flavor
        else:
            active.append(new_flavor)

        # 3i. 轻量双极对冲 & 中度生气强制清空积极味道
        if _is_moderate_angry_owner(new_flavor):
            active = [f for f in active if f.polarity is not FlavorPolarity.POSITIVE]
        elif new_intensity >= HIGH_INTENSITY_THRESHOLD or (
            new_flavor.flavor_id == "angry" and new_flavor.target_scope == "owner"
        ):
            dampened: list[ActiveFlavor] = []
            for item in active:
                if item is new_flavor:
                    dampened.append(item)
                    continue
                if item.polarity is not new_flavor.polarity and not _is_moderate_angry_owner(item):
                    half = item.intensity * 0.5
                    if half >= INTENSITY_CLEAR_THRESHOLD:
                        dampened.append(replace(item, intensity=half, updated_at=ts))
                else:
                    dampened.append(item)
            active = dampened

    return FlavorStateSnapshot(
        active=_sort_and_trim_active(active),
        cooldowns=tuple(sorted((k, v) for k, v in cooldowns.items() if v > ts)),
        habituation=tuple((fid, vals[0], vals[1]) for fid, vals in sorted(hab_map.items())),
        last_turn_closed_cleanly=last_closed_cleanly,
        last_closed_at=last_closed_at,
        silence_anchor_ts=silence_anchor_ts,
    )


# ---------------------------------------------------------------------------
# 语义归因提取：原型匹配注入 + 无 ONNX 纯规则回退
# ---------------------------------------------------------------------------

AFFECT_PROTOTYPE_ANCHORS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "joy_smug": ("夸你做得真棒好厉害", "给你投喂小零食奖励你", "今天表现满分小得意"),
        "warm_cozy": ("谢谢你一直陪着我聊", "有你在身边感觉很安心", "想静静靠着你慢慢聊天"),
        "flustered": ("你好可爱我最喜欢你了", "直球表白心动贴贴", "夸你可爱害羞脸红"),
        "excited": ("快看这个超有趣的新视频", "聊到最喜欢的新番好激动", "重大好消息好期待分享给你"),
        "hurt_chain": ("懒得理你别来找我了", "随便你吧反正不重要", "敷衍冷落不想跟你说话"),
        "angry_external": (
            "老板同事甲方太奇葩气死我了",
            "外面遇到离谱破事真气人",
            "排位队友太坑了气死了",
        ),
        "angry_owner": ("你好烦啊闭嘴别吵我", "真没用好蠢人工智障", "少废话滚开讨厌你"),
        "worried": ("发烧感冒头疼不舒服去医院", "熬夜通宵撑不住好累失眠", "状态很差心里难受"),
        "down_guilty_guilt": ("你说错了搞错了记错了", "不是这样的你弄反了", "这次搞砸了答错了"),
        "down_guilty_loss": ("没兴趣不想看挺无聊的", "懒得看你发的东西", "没空搭理这个分享"),
        "soothing": ("摸摸头顺毛别生气啦", "乖啦哄哄你抱抱贴贴", "给你买好吃的不气不气"),
        "sincere_apology": (
            "对不起刚才是我不好我错了",
            "认真向你道歉不该那样说",
            "抱歉是我太过分了",
        ),
        "reassurance": ("我没事啦放心吧已经好多了", "平安到家了别担心", "没关系不怪你别放在心上"),
    }
)

_PROTOTYPE_LABEL_TO_SPEC: Mapping[str, tuple[str, float, TargetScope, bool, bool, str]] = (
    MappingProxyType(
        {
            "joy_smug": ("joy_smug", 0.45, "owner", False, False, ""),
            "warm_cozy": ("warm_cozy", 0.42, "owner", False, False, ""),
            "flustered": ("flustered", 0.48, "owner", False, False, ""),
            "excited": ("excited", 0.48, "owner", False, False, ""),
            "hurt_chain": ("hurt_chain", 0.50, "owner", False, False, ""),
            "angry_external": ("angry", 0.45, "external", False, False, ""),
            "angry_owner": ("angry", 0.45, "owner", False, False, ""),
            "worried": ("worried", 0.48, "owner", False, False, ""),
            "down_guilty_guilt": ("down_guilty", 0.45, "owner", False, False, "guilt"),
            "down_guilty_loss": ("down_guilty", 0.45, "owner", False, False, "loss"),
            "soothing": ("warm_cozy", 0.35, "owner", True, False, ""),
            "sincere_apology": ("warm_cozy", 0.32, "owner", True, True, ""),
            "reassurance": ("warm_cozy", 0.32, "owner", True, False, "reassurance"),
        }
    )
)

_EXTERNAL_SUBJECT_RE = re.compile(
    r"(?:老板|上司|领导|同事|甲方|客户|老师|导师|室友|邻居|物业|客服|路人|队友|那帮人|那群人|那个人|别人|公司|破公司|破事|排位|快递|外卖)"
)
_ANGER_LEXICAL_RE = re.compile(
    r"(?:气死|气死了|气人|烦死|离谱|奇葩|太过分|无语死了|坑死|坑爹|傻逼|智障|讨厌死了|受够了|血压飙升|想骂人)"
)
_ANGRY_OWNER_RE = re.compile(
    r"(?:你好烦|真烦人|别烦我|闭嘴|滚开|滚吧|滚啊|真没用|你好蠢|好蠢|笨死了|少废话|别吵了|人工智障|垃圾机器人|讨厌你|懒得理你)"
)
_SINCERE_APOLOGY_RE = re.compile(
    r"(?:对不起|很抱歉|真抱歉|是我不好|我错了|刚才是我的错|不该那样|认真道歉|向你道歉|是我太过分)"
)
_SOOTHING_RE = re.compile(
    r"(?:摸摸头|顺毛|别生气|不气不气|消消气|乖啦|哄哄|抱抱|贴贴|给你买|请你吃)"
)
_REASSURANCE_RE = re.compile(
    r"(?:我没事|没事了|没事啦|放心吧|别担心|不用担心|好多了|已经好了|平安到家|没关系|不怪你|别自责)"
)
_JOY_SMUG_RE = re.compile(
    r"(?:夸夸|真棒|好厉害|太厉害|干得好|做得好|真聪明|满分|奖励你|投喂|小鱼干|真行|超棒)"
)
_FLUSTERED_RE = re.compile(
    r"(?:好可爱|可爱死了|最喜欢你|好喜欢你|超喜欢你|心动|亲亲|宝贝|脸红|想抱你)"
)
_WARM_COZY_RE = re.compile(
    r"(?:谢谢你陪|有你在真好|陪陪我|好安心|很安心|和你聊天很开心|靠着你|慢慢聊|温暖)"
)
_EXCITED_RE = re.compile(
    r"(?:快看|新番|新视频|神作|太酷了|超绝|重大消息|好期待|好激动|安利你|刚刷到|太牛了)"
)
_HURT_OWNER_RE = re.compile(
    r"(?:不想理你|以后别找我|别发消息了|你走开|懒得跟你说|随便你吧|反正不重要|别来烦我)"
)
_WORRIED_RE = re.compile(
    r"(?:发烧|感冒|头疼|头痛|胃疼|生病|去医院|熬夜|通宵|撑不住|失眠|好难受|不舒服|心好累)"
)
_WORRIED_HEAVY_RE = re.compile(r"(?:去医院|高烧|发烧|撑不住|通宵|难受死了|吐了|晕倒)")
_GUILT_RE = re.compile(r"(?:你说错了|你搞错了|答错了|记错了|你弄错了|说反了|搞砸了|完全错了)")
_LOSS_RE = re.compile(r"(?:没兴趣|不想看|好无聊|懒得看|没空看)")


def extract_affect_stimuli(
    text: str,
    *,
    prototype_matches: Sequence[Any] = (),
    is_owner_dm: bool = False,
    in_sleep_hours: bool = False,
    frame_confidence: float = 1.0,
    prototype_min_score: float = 0.55,
) -> tuple[AffectStimulus, ...]:
    """从主人私聊文本与可选 `LocalTextMatcher` 原型匹配结果提取 8 维情绪刺激。

    隔离底线：非主人私聊（`is_owner_dm=False`）物理直接返回空元组 `()`。
    无 ONNX 时自动走词面与确定性规则回退，清晰区分 `target_scope="external"` 与 `"owner"`。
    """
    if not is_owner_dm:
        return ()

    cleaned = (text or "").strip()
    base_conf = _clamp_float(float(frame_confidence), 0.0, 1.0)
    min_score = _clamp_float(float(prototype_min_score), 0.10, 0.99)

    # 按 (flavor_id, target_scope, branch_hint, is_soothing, is_sincere_apology) 去重合并
    merged: dict[tuple[str, str, str, bool, bool], AffectStimulus] = {}

    def _add(stim: AffectStimulus) -> None:
        key = (
            stim.flavor_id,
            stim.target_scope,
            stim.branch_hint,
            stim.is_soothing,
            stim.is_sincere_apology,
        )
        prev = merged.get(key)
        if prev is None or (stim.delta, stim.confidence) > (prev.delta, prev.confidence):
            merged[key] = stim

    # 1. 消费上游 LocalTextMatcher 原型匹配结果（支持 vector / lexical）
    for match in prototype_matches:
        label = str(getattr(match, "label", "") or "").strip()
        try:
            score = float(getattr(match, "score", 0.0))
        except (TypeError, ValueError):
            continue
        mode = str(getattr(match, "match_mode", "lexical") or "lexical").strip()
        if not math.isfinite(score) or score < min_score:
            continue
        spec = _PROTOTYPE_LABEL_TO_SPEC.get(label)
        if spec is None:
            continue
        fid, base_delta, scope, is_sooth, is_apol, branch = spec
        if fid == "angry" and scope == "owner":
            # 若文本显式指向外部吐槽对象且未直接指责机器人，纠正为 external
            if (
                cleaned
                and _EXTERNAL_SUBJECT_RE.search(cleaned)
                and not _ANGRY_OWNER_RE.search(cleaned)
            ):
                scope = "external"
        eff_conf = _clamp_float(base_conf * min(1.0, score / max(min_score, 0.5)), 0.0, 1.0)
        scaled_delta = base_delta * _clamp_float(score, 0.5, 1.0)
        if fid == "angry" and scope == "owner":
            scaled_delta = min(scaled_delta, ANGRY_OWNER_SINGLE_DELTA_CAP)
        _add(
            AffectStimulus(
                flavor_id=fid,
                delta=scaled_delta,
                target_scope=scope,
                confidence=eff_conf,
                source="vector" if mode == "vector" else "lexical",
                is_soothing=is_sooth,
                is_sincere_apology=is_apol,
                branch_hint=branch,
            )
        )

    # 2. 确定性词面与规则回退（无 ONNX 始终可用）
    if cleaned:
        if _SINCERE_APOLOGY_RE.search(cleaned):
            _add(
                AffectStimulus(
                    flavor_id="warm_cozy",
                    delta=0.32,
                    target_scope="owner",
                    confidence=base_conf,
                    source="rule",
                    is_soothing=True,
                    is_sincere_apology=True,
                )
            )
        if _SOOTHING_RE.search(cleaned):
            _add(
                AffectStimulus(
                    flavor_id="warm_cozy",
                    delta=0.35,
                    target_scope="owner",
                    confidence=base_conf,
                    source="rule",
                    is_soothing=True,
                )
            )
        if _REASSURANCE_RE.search(cleaned):
            _add(
                AffectStimulus(
                    flavor_id="warm_cozy",
                    delta=0.32,
                    target_scope="owner",
                    confidence=base_conf,
                    source="rule",
                    is_soothing=True,
                    branch_hint="reassurance",
                )
            )

        # 严格区分 angry(owner) 与 angry(external)
        if _ANGRY_OWNER_RE.search(cleaned):
            _add(
                AffectStimulus(
                    flavor_id="angry",
                    delta=0.48,
                    target_scope="owner",
                    confidence=base_conf,
                    source="rule",
                )
            )
        elif _EXTERNAL_SUBJECT_RE.search(cleaned) and _ANGER_LEXICAL_RE.search(cleaned):
            _add(
                AffectStimulus(
                    flavor_id="angry",
                    delta=0.46,
                    target_scope="external",
                    confidence=base_conf,
                    source="rule",
                )
            )

        if _HURT_OWNER_RE.search(cleaned) and not in_sleep_hours:
            _add(
                AffectStimulus(
                    flavor_id="hurt_chain",
                    delta=0.52,
                    target_scope="owner",
                    confidence=base_conf,
                    source="rule",
                )
            )

        if _WORRIED_RE.search(cleaned):
            is_heavy = bool(_WORRIED_HEAVY_RE.search(cleaned))
            _add(
                AffectStimulus(
                    flavor_id="worried",
                    delta=0.78 if is_heavy else 0.48,
                    target_scope="owner",
                    confidence=base_conf,
                    source="rule",
                    branch_hint="heavy" if is_heavy else "mild",
                )
            )

        if _GUILT_RE.search(cleaned):
            _add(
                AffectStimulus(
                    flavor_id="down_guilty",
                    delta=0.48,
                    target_scope="owner",
                    confidence=base_conf,
                    source="rule",
                    branch_hint="guilt",
                )
            )
        elif _LOSS_RE.search(cleaned) and not in_sleep_hours:
            _add(
                AffectStimulus(
                    flavor_id="down_guilty",
                    delta=0.46,
                    target_scope="owner",
                    confidence=base_conf,
                    source="rule",
                    branch_hint="loss",
                )
            )

        if _FLUSTERED_RE.search(cleaned):
            _add(
                AffectStimulus(
                    flavor_id="flustered",
                    delta=0.50,
                    target_scope="owner",
                    confidence=base_conf,
                    source="rule",
                )
            )
        if _JOY_SMUG_RE.search(cleaned):
            _add(
                AffectStimulus(
                    flavor_id="joy_smug",
                    delta=0.46,
                    target_scope="owner",
                    confidence=base_conf,
                    source="rule",
                )
            )
        if _EXCITED_RE.search(cleaned):
            _add(
                AffectStimulus(
                    flavor_id="excited",
                    delta=0.50,
                    target_scope="owner",
                    confidence=base_conf,
                    source="rule",
                )
            )
        if _WARM_COZY_RE.search(cleaned):
            _add(
                AffectStimulus(
                    flavor_id="warm_cozy",
                    delta=0.44,
                    target_scope="owner",
                    confidence=base_conf,
                    source="rule",
                )
            )

    return tuple(merged.values())


# ---------------------------------------------------------------------------
# 台前复合自然短句渲染、1–6 句私聊弹性篇幅、拆泡与表情包桶轻偏置
# ---------------------------------------------------------------------------

_FORBIDDEN_CUE_RE = re.compile(
    r"[0-9０-９]"
    r"|\b(?:joy_smug|warm_cozy|flustered|excited|hurt_chain|angry|worried|down_guilty"
    r"|moderate|cooling|afterglow|softened|longing|tidal|chain|owner|external"
    r"|intensity|ttl|ema|ptsd|id|ego|superego)\b"
    r"|(?:抑郁症?|焦虑症|双相|多巴胺|血清素|皮质醇|依恋障碍|边缘型|创伤应激|神经质|本我|自我|超我)",
    re.IGNORECASE,
)

_SINGLE_CUE_POOL: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "joy_smug:active": (
            "心里美滋滋的还有点小得意，语气轻快活泼，忍不住想多聊两句",
            "被夸得眉开眼笑，带着点藏不住的小骄傲顺着话头往下接",
        ),
        "joy_smug:peak": (
            "高兴得整个人都轻飘飘的，满脑子亮晶晶的雀跃，话匣子一下就开了",
            "开心劲正上头，带着满格小得意和明快劲儿自然展开聊",
        ),
        "joy_smug:afterglow": (
            "刚才那阵开心的余温还在心里暖烘烘留着，语气轻快松弛很舒展",
            "心头还挂着一点甜滋滋的余韵，接话带笑意、不紧绷",
        ),
        "warm_cozy:active": (
            "心里踏实又暖融融的，像窝在软沙发边靠着聊天，语气亲近柔和",
            "觉得很安心自在，带着熟人般的柔软依赖感顺顺当当接着聊",
        ),
        "warm_cozy:peak": (
            "心里被暖意填得满满当当，很珍惜这会儿安静贴近的陪伴感",
            "整个人都松软下来，语气格外温柔亲近，愿意慢慢多说几句",
        ),
        "warm_cozy:afterglow": (
            "刚才聊出来的那股暖意还在心底慢慢散开，语气舒缓笃定很贴心",
            "余温还留着，说话软软稳稳的，透着安静的亲近感",
        ),
        "flustered:active": (
            "耳根有点发烫不好意思，嘴上想故作镇定硬撑一下，语气却藏不住发软",
            "被戳得心跳漏了半拍，有点害羞嘴硬，带着点扭捏的小雀跃回话",
        ),
        "excited:active": (
            "一下被点燃了兴致，眼睛亮晶晶的满脑子想分享，语速轻快停不住",
            "正好撞上心头好特别来劲，迫不及待想把脑子里的念头全倒出来",
        ),
        "excited:peak": (
            "整个人兴奋得像冒着小泡泡，分享欲彻底打开，顺着热爱的话题畅快展开",
            "兴头正旺得不行，字里行间全是亮堂堂的期待和冲劲",
        ),
        "excited:afterglow": (
            "刚才聊嗨的热乎劲还没完全退下去，心里仍亮堂堂的，语气轻快带余韵",
            "兴奋过后的好心情还挂在嘴角，顺着话题舒展自然地续聊",
        ),
        "hurt_chain:hurt": (
            "心里闷闷的有点委屈，不想大吵大闹但话明显收紧了，带着点别扭和涩意",
            "感觉被冷落了一下心里发酸，说话偏短带点小委屈，等着认真缓和",
        ),
        "hurt_chain:softened": (
            "委屈劲已经退下去大半，心里还有一点没完全散的别扭，语气比之前软和些",
            "气闷慢慢化开了些，虽还留着一点小介意，但愿意顺着台阶接话",
        ),
        "hurt_chain:longing": (
            "先前的委屈早淡成了一点闷闷的挂念，见到搭话悄悄松了口气，语气微软",
            "心里其实惦记着这边的动静，带着点不好意思承认的想念接上话",
        ),
        "angry:external:mild": (
            "替你觉得那边的事真离谱，跟着同仇敌忾气鼓鼓地吐槽几句站你这边",
            "听着就跟着来气，忍不住替你抱不平，语气带着护短的小火气",
        ),
        "angry:owner:mild": (
            "有点气鼓鼓想轻哼两声理论几句，语气带点小炸毛但不至于真翻脸",
            "心里不太痛快有点小别扭，说话带刺儿收着点，哄一哄其实容易软",
        ),
        "angry:owner:moderate": (
            "是真的不太高兴了，态度冷下来直接表明底线，不顺毛也不说伤人的话",
            "心里这股火还没消，语气偏冷简短直接，需要认真缓和而不是敷衍",
        ),
        "angry:owner:cooling": (
            "气已经退下去一半，嘴上还稍微端着点架子，但好好说话其实能接住",
            "还在慢慢消气中，语气略带别扭克制，不再硬邦邦顶回去",
        ),
        "worried:mild": (
            "心里稍微揪着一点放不下，语气放轻关切着这边的情况，别显得唠叨",
            "隐隐有点惦记不放心，说话稳稳软软的，顺手关心一句状态",
        ),
        "worried:heavy": (
            "心里挺揪着担心的，把玩笑先收起来，语气温稳实在地护着关照状态",
            "挂念得有点紧，说话放缓放稳，真心实意地惦记着这边有没有撑好",
        ),
        "down_guilty:guilt": (
            "发现自己弄岔了有点心虚懊恼，语气放软老老实实认个错不硬拗",
            "心里过意不去有点蔫蔫的，说话带着小心和愧意，乖乖把话圆回来",
        ),
        "down_guilty:loss": (
            "兴冲冲递出去的话没被接住，心里空落落有点蔫，语气收短淡了些",
            "有股淡淡的失落感压在心头，说话没刚才那么跳脱，安静收着接一句",
        ),
    }
)

_COMPOSITE_CUE_POOL: Mapping[tuple[str, str], tuple[str, ...]] = MappingProxyType(
    {
        ("hurt_chain", "joy_smug"): (
            "本来还有点委屈想端着，结果被这一哄又憋不住有点开心，嘴硬心软地接话",
            "心头那点酸意还没散净，偏又被逗出点笑意，带着别扭的小开心回话",
        ),
        ("hurt_chain", "warm_cozy"): (
            "先前那点委屈慢慢被暖意裹软了，心里既有点小酸涩又觉得被稳稳接住",
            "带着一点未散的小委屈，却又忍不住往这份温和靠拢，语气软软的",
        ),
        ("hurt_chain", "flustered"): (
            "本来还委屈着想绷住脸，被突然一哄反而有点不好意思，半别扭半发软",
            "心里还挂着点小酸意，偏偏又被撩得耳根发烫，嘴硬着把话接回来",
        ),
        ("worried", "warm_cozy"): (
            "心里还惦记着刚才的状态有点不放心，但听好好说话松了口气，语气稳稳暖暖的",
            "挂念还没完全放下，可这份亲近让心安稳不少，柔声细气地接着聊",
        ),
        ("angry", "flustered"): (
            "本来气鼓鼓想理论两句，被一顺毛反而有点不好意思，语气半凶半软",
            "火气被顺毛戳漏了气，嘴上还想端一下却藏不住害羞发软",
        ),
        ("angry", "warm_cozy"): (
            "心里还留着点没散完的小火气，但这份温和让语气松了不少，略带别扭地接话",
            "本来还在气头上，被稳稳接住后缓和下来，嘴硬心软地往回落",
        ),
        ("angry", "excited"): (
            "一边替这糟心事气得直吐槽，一边又聊上了头停不住，护短又带劲",
            "吐槽欲和兴奋劲撞一块儿了，同仇敌忾地越说越来神",
        ),
        ("down_guilty", "warm_cozy"): (
            "心里还带着点小失落或心虚，但被温和接住后松了口气，乖乖软软地接着聊",
            "原本有点蔫蔫的，靠着这份安心慢慢缓过来，语气轻柔老实",
        ),
        ("excited", "joy_smug"): (
            "又得意又来劲，整个人像装了小马达似的，痛快舒展地顺着话头猛聊",
            "开心和兴奋叠一块儿了，眉飞色舞停不下来，自然多聊几句",
        ),
        ("warm_cozy", "joy_smug"): (
            "心里既踏实又美滋滋的，像晒足太阳一样松弛轻快，带笑顺顺当当聊开",
            "安心和小得意揉在一块，语气甜润自在，舒服地多接几句",
        ),
        ("flustered", "warm_cozy"): (
            "心里暖融融的又藏着一点害羞发烫，语气软绵绵带点小嘴硬",
            "亲近感里混着点不好意思，柔柔轻轻地顺着聊下去",
        ),
    }
)

_GENERIC_BIPOLAR_COMPOSITE_CUES: tuple[str, ...] = (
    "心里一边还挂着点没散完的小别扭，一边又被带出些暖意，语气半收半软",
    "情绪里混着点小拉扯，既留着几分在意又透着亲近，自然真切地接上话",
)
_GENERIC_POSITIVE_COMPOSITE_CUES: tuple[str, ...] = (
    "心里亮堂又松弛，好心情一层叠着一层，轻快舒展地顺着话头多聊几句",
    "暖意和雀跃一块儿涌上来，语气活泼自在，很愿意放开多说几句",
)
_GENERIC_NEGATIVE_COMPOSITE_CUES: tuple[str, ...] = (
    "心里压着几分沉闷和别扭，话意收得克制真实，不硬装没事也不说重话",
    "心情偏低还带着点没消完的介意，语气放缓偏短，老老实实接着回",
)

_STICKER_BIAS_BY_KEY: Mapping[str, tuple[tuple[str, float], ...]] = MappingProxyType(
    {
        "angry:owner:moderate": (
            ("炸毛", 1.30),
            ("无语", 1.20),
            ("开心", 0.25),
            ("夸夸", 0.25),
            ("贴贴", 0.30),
        ),
        "angry:owner:cooling": (("炸毛", 1.15), ("傲娇", 1.20), ("开心", 0.55)),
        "angry:owner:mild": (("炸毛", 1.20), ("傲娇", 1.20), ("开心", 0.55)),
        "angry:external:mild": (("炸毛", 1.25), ("无语", 1.20)),
        "hurt_chain:hurt": (("委屈", 1.35), ("开心", 0.30), ("夸夸", 0.35), ("调皮", 0.40)),
        "hurt_chain:softened": (("委屈", 1.20), ("贴贴", 1.15), ("调皮", 0.60)),
        "hurt_chain:longing": (("委屈", 1.15), ("贴贴", 1.20), ("调皮", 0.65)),
        "worried:heavy": (("委屈", 1.20), ("贴贴", 1.15), ("调皮", 0.35), ("开心", 0.40)),
        "worried:mild": (("委屈", 1.15), ("贴贴", 1.15), ("调皮", 0.45), ("开心", 0.50)),
        "down_guilty:guilt": (("心虚", 1.30), ("委屈", 1.15), ("调皮", 0.40)),
        "down_guilty:loss": (("委屈", 1.25), ("开心", 0.45), ("调皮", 0.45)),
        "joy_smug": (
            ("开心", 1.30),
            ("调皮", 1.20),
            ("夸夸", 1.15),
            ("委屈", 0.50),
            ("炸毛", 0.50),
        ),
        "warm_cozy": (("贴贴", 1.30), ("开心", 1.15), ("炸毛", 0.40), ("无语", 0.50)),
        "flustered": (("傲娇", 1.30), ("贴贴", 1.20), ("无语", 0.50)),
        "excited": (("开心", 1.25), ("夸夸", 1.25), ("调皮", 1.20), ("委屈", 0.50)),
    }
)


def _sanitize_cue_text(raw: str) -> str:
    cleaned = " ".join(str(raw or "").split()).strip()
    if not cleaned:
        return ""
    if _FORBIDDEN_CUE_RE.search(cleaned):
        return ""
    return cleaned[:MAX_AFFECT_CUE_CHARS]


def _single_pool_key(flavor: ActiveFlavor) -> str:
    if flavor.flavor_id == "angry":
        return f"angry:{flavor.target_scope}:{flavor.stage}"
    return f"{flavor.flavor_id}:{flavor.stage}"


def _resolve_single_candidates(
    flavor: ActiveFlavor,
    cue_overrides: Mapping[str, Sequence[str]] | None,
) -> list[tuple[str, str]]:
    key = _single_pool_key(flavor)
    override_raw = None
    if cue_overrides:
        override_raw = cue_overrides.get(key) or cue_overrides.get(flavor.flavor_id)

    pool: Sequence[str] = ()
    if override_raw:
        valid_override = tuple(c for c in (_sanitize_cue_text(x) for x in override_raw) if c)
        if valid_override:
            pool = valid_override

    if not pool:
        pool = (
            _SINGLE_CUE_POOL.get(key)
            or _SINGLE_CUE_POOL.get(f"{flavor.flavor_id}:active")
            or _SINGLE_CUE_POOL.get(f"{flavor.flavor_id}:mild")
            or ("情绪略有起伏，顺着眼下气氛自然接话",)
        )
    return [(f"aff_{key}_v{i + 1}", text[:MAX_AFFECT_CUE_CHARS]) for i, text in enumerate(pool)]


def _resolve_composite_candidates(
    primary: ActiveFlavor,
    secondary: ActiveFlavor,
    cue_overrides: Mapping[str, Sequence[str]] | None,
) -> list[tuple[str, str]]:
    pair_key_fwd = (primary.flavor_id, secondary.flavor_id)
    pair_key_rev = (secondary.flavor_id, primary.flavor_id)
    override_key = f"{primary.flavor_id}+{secondary.flavor_id}"

    pool: Sequence[str] = ()
    if cue_overrides and override_key in cue_overrides:
        valid_override = tuple(
            c for c in (_sanitize_cue_text(x) for x in cue_overrides[override_key]) if c
        )
        if valid_override:
            pool = valid_override

    if not pool:
        pool = _COMPOSITE_CUE_POOL.get(pair_key_fwd) or _COMPOSITE_CUE_POOL.get(pair_key_rev) or ()
    if not pool:
        if primary.polarity is not secondary.polarity:
            pool = _GENERIC_BIPOLAR_COMPOSITE_CUES
        elif primary.polarity is FlavorPolarity.POSITIVE:
            pool = _GENERIC_POSITIVE_COMPOSITE_CUES
        else:
            pool = _GENERIC_NEGATIVE_COMPOSITE_CUES

    tag = f"{primary.flavor_id}_{secondary.flavor_id}"
    return [
        (f"aff_comp_{tag}_v{i + 1}", text[:MAX_AFFECT_CUE_CHARS]) for i, text in enumerate(pool)
    ]


def _resolve_sticker_bias(flavor: ActiveFlavor) -> tuple[tuple[str, float], ...]:
    key = _single_pool_key(flavor)
    return _STICKER_BIAS_BY_KEY.get(key) or _STICKER_BIAS_BY_KEY.get(flavor.flavor_id) or ()


def render_affect_expression(
    snapshot: FlavorStateSnapshot,
    *,
    tone_cue_level: str = "P7",
    owner_message_chars: int = 0,
    last_cue_id: str = "",
    rng: random.Random | None = None,
    cue_overrides: Mapping[str, Sequence[str]] | None = None,
) -> AffectExpressionBundle:
    """将活跃情绪快照渲染为台前短句（<=70 字）、1–6 句篇幅、拆泡缩放与表情包偏置。"""
    if str(tone_cue_level or "").strip().upper() in YIELD_TONE_CUE_LEVELS:
        return AffectExpressionBundle(yielded_reason="tone_cue_yield")
    if not snapshot.active:
        return AffectExpressionBundle(yielded_reason="neutral")

    primary = snapshot.active[0]
    moderate_angry = _is_moderate_angry_owner(primary) or any(
        _is_moderate_angry_owner(f) for f in snapshot.active
    )

    secondary: ActiveFlavor | None = None
    if len(snapshot.active) >= 2:
        cand = snapshot.active[1]
        if cand.intensity >= SECONDARY_COMPOSITE_MIN_INTENSITY and not (
            moderate_angry and cand.polarity is FlavorPolarity.POSITIVE
        ):
            secondary = cand

    if secondary is not None:
        candidates = _resolve_composite_candidates(primary, secondary, cue_overrides)
    else:
        candidates = _resolve_single_candidates(primary, cue_overrides)

    filtered = [item for item in candidates if item[0] != last_cue_id] or candidates
    cue_id, cue_text = rng.choice(filtered) if rng is not None else filtered[0]
    cue_text = _sanitize_cue_text(cue_text) or "心里有点起伏，顺着眼下气氛自然接话"

    # 弹性篇幅（1–6 句）与 max_output_tokens
    is_high_arousal = primary.flavor_id == "excited" or (
        primary.flavor_id == "joy_smug"
        and (primary.intensity >= HIGH_INTENSITY_THRESHOLD or primary.stage == "peak")
    )
    is_bipolar_composite = (
        secondary is not None and primary.polarity is not secondary.polarity and not moderate_angry
    )
    is_warm_or_soft = primary.flavor_id in {
        "warm_cozy",
        "worried",
        "flustered",
    } or primary.stage in {"afterglow", "softened", "longing"}

    if moderate_angry:
        length_guidance = "1–2 句偏冷直接，明确表达不爽与边界，不顺毛也不人身攻击"
        max_output_tokens = 260
    elif is_high_arousal or is_bipolar_composite:
        length_guidance = "3–6 句自然展开，聊嗨了或情绪拉扯时放开说，禁止客服说明文与分点清单"
        max_output_tokens = 560
    elif is_warm_or_soft:
        length_guidance = "2–5 句舒展口语，给足关心与情绪承接，随对方话量自然贴合"
        max_output_tokens = 480
    else:
        length_guidance = "1–3 句偏短克制，真实收着说、略带别扭或克制，不硬凑字数"
        max_output_tokens = 320

    # 主人长段倾诉（>= 80 字）自适应放开，不被短句情绪收紧
    if int(owner_message_chars) >= OWNER_LONG_MESSAGE_CHARS:
        if moderate_angry:
            length_guidance = (
                "对方发了长段内容，先保持克制边界并按话量完整回应（2–4 句），不敷衍也不人身攻击"
            )
            max_output_tokens = max(max_output_tokens, 460)
        else:
            length_guidance = (
                "对方发了长段倾诉，按对方话量自然放开充分回应（3–6 句），不被短句收紧，禁分点清单"
            )
            max_output_tokens = max(max_output_tokens, 600)

    # 拆泡节奏缩放与中度生气单泡直出
    if moderate_angry:
        bubble_delay_scale = BUBBLE_DELAY_SCALE_DEFAULT
        affect_disables_split = True
    elif is_high_arousal:
        bubble_delay_scale = BUBBLE_DELAY_SCALE_FAST
        affect_disables_split = False
    elif primary.flavor_id in {"warm_cozy", "worried"} or primary.stage in {
        "afterglow",
        "softened",
        "longing",
    }:
        bubble_delay_scale = BUBBLE_DELAY_SCALE_CALM
        affect_disables_split = False
    else:
        bubble_delay_scale = BUBBLE_DELAY_SCALE_DEFAULT
        affect_disables_split = False

    return AffectExpressionBundle(
        affect_cue=cue_text,
        cue_id=cue_id,
        length_guidance=length_guidance,
        max_output_tokens=max_output_tokens,
        bubble_delay_scale=bubble_delay_scale,
        affect_disables_split=affect_disables_split,
        sticker_bucket_bias=_resolve_sticker_bias(primary),
        yielded_reason="",
    )


# ---------------------------------------------------------------------------
# 紧凑 JSON 编解码（<= 8192 UTF-8 字节，绝不落盘 offline_gap_detected）
# ---------------------------------------------------------------------------


def serialize_flavor_snapshot(snapshot: FlavorStateSnapshot) -> str:
    """将 `FlavorStateSnapshot` 序列化为 schema v1 紧凑 JSON（UTF-8 <= 8192 字节）。

    严禁序列化 `offline_gap_detected`。
    """
    active_list = [
        {
            "id": item.flavor_id,
            "k": str(item.kind),
            "p": str(item.polarity),
            "st": item.stage,
            "sc": item.target_scope,
            "sa": item.started_at,
            "ua": item.updated_at,
            "ea": item.expires_at,
            "tau": round(item.tau_seconds, 2),
            "i": round(item.intensity, 4),
        }
        for item in snapshot.active[:MAX_ACTIVE_FLAVORS]
    ]
    cooldowns_dict = {str(k): int(v) for k, v in snapshot.cooldowns if str(k) and int(v) > 0}
    hab_dict = {
        str(fid): [round(float(factor), 4), int(ts)]
        for fid, factor, ts in snapshot.habituation
        if str(fid) in VALID_FLAVOR_IDS
    }
    payload: dict[str, Any] = {
        "v": AFFECT_SNAPSHOT_SCHEMA_VERSION,
        "active": active_list,
        "cooldowns": cooldowns_dict,
        "habituation": hab_dict,
        "closed": bool(snapshot.last_turn_closed_cleanly),
        "closed_at": int(snapshot.last_closed_at),
        "silence_anchor_ts": int(snapshot.silence_anchor_ts),
    }

    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) <= MAX_AFFECT_JSON_BYTES:
        return raw

    # 防御性裁剪非核心映射以保证严格 <= 8192 字节
    payload["habituation"] = {}
    payload["cooldowns"] = dict(list(cooldowns_dict.items())[:8])
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > MAX_AFFECT_JSON_BYTES:
        raise ValueError(f"serialized affect_flavors_json exceeds {MAX_AFFECT_JSON_BYTES} bytes")
    return raw


def parse_flavor_snapshot_strict(
    raw_json: str | None,
) -> tuple[FlavorStateSnapshot, bool]:
    """解析 `affect_flavors_json` 并返回 `(snapshot, is_corrupt)`；任何损坏输入安全回退空快照。"""
    if raw_json is None:
        return FlavorStateSnapshot(), False
    if not isinstance(raw_json, str):
        return FlavorStateSnapshot(), True
    stripped = raw_json.strip()
    if not stripped or stripped == "{}":
        return FlavorStateSnapshot(), False
    if len(stripped.encode("utf-8")) > MAX_AFFECT_JSON_BYTES:
        return FlavorStateSnapshot(), True

    try:
        data = json.loads(stripped)
    except (ValueError, TypeError):
        return FlavorStateSnapshot(), True

    if not isinstance(data, dict):
        return FlavorStateSnapshot(), True
    if not data:
        return FlavorStateSnapshot(), False

    ver = data.get("v")
    if isinstance(ver, bool) or ver != AFFECT_SNAPSHOT_SCHEMA_VERSION:
        return FlavorStateSnapshot(), True

    is_corrupt = False
    active_items: list[ActiveFlavor] = []
    raw_active = data.get("active", [])
    if not isinstance(raw_active, list):
        return FlavorStateSnapshot(), True

    for entry in raw_active:
        if not isinstance(entry, dict):
            is_corrupt = True
            continue
        fid = str(entry.get("id") or "").strip()
        if fid not in VALID_FLAVOR_IDS:
            is_corrupt = True
            continue
        try:
            kind = FlavorKind(str(entry.get("k") or "tidal"))
            stage = str(entry.get("st") or "active").strip() or "active"
            scope_raw = str(entry.get("sc") or "owner").strip()
            scope: TargetScope = "external" if scope_raw == "external" else "owner"
            started_at = int(entry.get("sa", 0))
            updated_at = int(entry.get("ua", 0))
            expires_at = int(entry.get("ea", 0))
            tau = float(entry.get("tau", 950.0))
            intensity = float(entry.get("i", 0.5))
            if not (math.isfinite(tau) and tau > 0.0 and math.isfinite(intensity)):
                is_corrupt = True
                continue
            active_items.append(
                ActiveFlavor(
                    flavor_id=fid,
                    kind=kind,
                    polarity=FLAVOR_POLARITY[fid],
                    stage=stage,
                    target_scope=scope,
                    started_at=started_at,
                    updated_at=updated_at,
                    expires_at=expires_at,
                    tau_seconds=tau,
                    intensity=intensity,
                )
            )
        except (TypeError, ValueError):
            is_corrupt = True

    cooldowns: list[tuple[str, int]] = []
    raw_cooldowns = data.get("cooldowns", {})
    if isinstance(raw_cooldowns, dict):
        for k, v in raw_cooldowns.items():
            if isinstance(v, bool):
                is_corrupt = True
                continue
            try:
                ts_val = int(v)
            except (TypeError, ValueError):
                is_corrupt = True
                continue
            if str(k) and ts_val > 0:
                cooldowns.append((str(k), ts_val))
    elif raw_cooldowns is not None:
        is_corrupt = True

    habituation: list[tuple[str, float, int]] = []
    raw_hab = data.get("habituation", {})
    if isinstance(raw_hab, dict):
        for fid, pair in raw_hab.items():
            if (
                str(fid) not in VALID_FLAVOR_IDS
                or not isinstance(pair, (list, tuple))
                or len(pair) != 2
            ):
                is_corrupt = True
                continue
            try:
                factor = float(pair[0])
                ts_val = int(pair[1])
            except (TypeError, ValueError):
                is_corrupt = True
                continue
            if not math.isfinite(factor):
                is_corrupt = True
                continue
            habituation.append((str(fid), factor, ts_val))
    elif raw_hab is not None:
        is_corrupt = True

    try:
        closed = bool(data.get("closed", False))
        closed_at = int(data.get("closed_at", 0))
        silence_anchor_ts = int(data.get("silence_anchor_ts", 0))
    except (TypeError, ValueError):
        return FlavorStateSnapshot(), True

    snap = FlavorStateSnapshot(
        active=_sort_and_trim_active(active_items),
        cooldowns=tuple(sorted(cooldowns)),
        habituation=tuple(sorted(habituation)),
        last_turn_closed_cleanly=closed,
        last_closed_at=max(0, closed_at),
        silence_anchor_ts=max(0, silence_anchor_ts),
    )
    return snap, is_corrupt


def deserialize_flavor_snapshot(raw_json: str | None) -> FlavorStateSnapshot:
    """将 `affect_flavors_json` 反序列化为 `FlavorStateSnapshot`（损坏输入静默回退空快照）。"""
    snapshot, _ = parse_flavor_snapshot_strict(raw_json)
    return snapshot


# ---------------------------------------------------------------------------
# 只读只消费摘要构建（供看板与 v0.7.6 泛化预期 / DMN 复用）
# ---------------------------------------------------------------------------


def build_affect_readonly_summary(
    snapshot: FlavorStateSnapshot,
    *,
    now_ts: int,
    enabled: bool = True,
    offline_gap_detected: bool = False,
) -> AffectReadonlySummary:
    """构建脱敏只读 `AffectReadonlySummary`（绝不含内部强度浮点，透传 `offline_gap_detected`）。"""
    ts = max(0, int(now_ts))
    advanced = advance_flavors(snapshot, ts, offline_gap_detected=bool(offline_gap_detected))

    if not enabled:
        return AffectReadonlySummary(
            enabled=False,
            has_active=False,
            dominant_polarity="neutral",
            is_moderate_negative=False,
            active_items=(),
            last_turn_closed_cleanly=advanced.last_turn_closed_cleanly,
            offline_gap_detected=bool(offline_gap_detected),
        )

    active = advanced.active
    if not active:
        dominant: DominantPolarity = "neutral"
    else:
        polarities = {f.polarity for f in active}
        if polarities == {FlavorPolarity.POSITIVE}:
            dominant = "positive"
        elif polarities == {FlavorPolarity.NEGATIVE}:
            dominant = "negative"
        else:
            dominant = "mixed"

    is_moderate_negative = any(
        _is_moderate_angry_owner(f)
        or (f.flavor_id == "hurt_chain" and f.stage == "hurt")
        or (
            f.flavor_id == "worried"
            and (f.stage == "heavy" or f.intensity >= HIGH_INTENSITY_THRESHOLD)
        )
        for f in active
    )

    readonly_items = tuple(
        MappingProxyType(
            {
                "flavor_id": f.flavor_id,
                "label_zh": FLAVOR_LABELS_ZH.get(f.flavor_id, f.flavor_id),
                "polarity": str(f.polarity),
                "target_scope": f.target_scope,
                "stage": f.stage,
                "remaining_seconds": max(0, f.expires_at - ts),
            }
        )
        for f in active
    )

    return AffectReadonlySummary(
        enabled=True,
        has_active=bool(active),
        dominant_polarity=dominant,
        is_moderate_negative=is_moderate_negative,
        active_items=readonly_items,
        last_turn_closed_cleanly=advanced.last_turn_closed_cleanly,
        offline_gap_detected=bool(offline_gap_detected),
    )
