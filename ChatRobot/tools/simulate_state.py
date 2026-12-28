"""离线仿真 MUAI 状态机在多日剧本中的水位、档位切换与 P1–P7 分布（支持新旧内核对比）。

职责与边界：
- 仅调用生产 `StateEngine`、`state_math` 和人设旋钮驱动多日剧本仿真，严禁复制状态公式；
- 支持 `--kernel-mode {dual_scale,legacy}` 单核运行与 `--compare-kernels` 双核同种子对比门禁；
- 所有 SQLite 数据仅写入临时目录，100% 离线，不访问网络、LLM、生产实例或生产数据库；
- 对外入口：`CANONICAL_SCENARIOS`、`DEFAULT_COMPARE_THRESHOLDS`、`SCENARIOS`、
  `compare_scenario_kernels`、`main`、`run_scenario`。
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from core.config import Settings  # noqa: E402
from core.memory.database import SQLiteDatabase  # noqa: E402
from core.persona.instance_manager import InstanceManager, PresetData, PresetKnobs  # noqa: E402
from core.persona.state import GlobalStateSnapshot, StateEngine  # noqa: E402
from core.persona.state_math import MOOD_FAST_MAX, MOOD_FAST_MIN, PhysicalSignal  # noqa: E402

DEFAULT_FIXTURE_PERSONAS_DIR = ROOT / "tests" / "fixtures" / "personas"
DEFAULT_FIXTURE_PERSONA_ID = "synthetic_companion"

VALID_KERNEL_MODES: tuple[str, ...] = ("dual_scale", "legacy")
ACTIVITY_MODES: tuple[str, ...] = ("活跃", "摸鱼", "犯困", "休眠")
P_LEVEL_KEYS: tuple[str, ...] = tuple(f"P{index}" for index in range(1, 8))
MOOD_FAST_BUCKET_LABELS: tuple[str, ...] = (
    "-20--12",
    "-12--4",
    "-4-4",
    "4-12",
    "12-20",
)
DEFAULT_COMPARE_THRESHOLDS: dict[str, Any] = {
    "max_p_level_l1_shift": 0.45,
    "max_single_p_level_delta": 0.25,
    "require_no_new_dead_zone": True,
}


@dataclass(frozen=True)
class ScenarioEvent:
    """相对本地日历的一个物理信号事件。"""

    minute_of_day: int
    session_id: str
    user_id: str
    text: str
    burst_count: int = 1
    engaged: bool = True
    is_owner_dm: bool = False
    is_public_channel: bool = False
    is_direct_call: bool = False
    interest_hit_score: float = 0.0
    image_or_sticker_ratio: float = 0.0


@dataclass(frozen=True)
class Scenario:
    """一个可重复到每天的离线剧本。"""

    name: str
    description: str
    events: tuple[ScenarioEvent, ...]
    sample_session_id: str
    sample_user_id: str
    sample_is_owner_dm: bool = False
    sample_is_public_channel: bool = False


CANONICAL_SCENARIOS = (
    "balanced_chat",
    "group_spam",
    "owner_dm_burst",
    "night_recovery",
)

SCENARIO_ALIASES = {
    "balanced": "balanced_chat",
    "group_burst": "group_spam",
    "high_load_group": "group_spam",
    "owner_dm": "owner_dm_burst",
    "recovery": "night_recovery",
}


def _build_scenarios() -> dict[str, Scenario]:
    balanced_events = (
        ScenarioEvent(9 * 60, "qq:group:sim", "qq:user:group", "早上随口聊两句", burst_count=1),
        ScenarioEvent(
            13 * 60, "qq:group:sim", "qq:user:group", "午间分享一个有趣话题", burst_count=2
        ),
        ScenarioEvent(
            18 * 60,
            "qq:dm:owner",
            "qq:user:owner",
            "主公分享了今天的见闻",
            burst_count=2,
            is_owner_dm=True,
            interest_hit_score=62.0,
        ),
        ScenarioEvent(21 * 60, "qq:group:sim", "qq:user:group", "晚上轻松收尾", burst_count=1),
    )
    group_spam_events = tuple(
        ScenarioEvent(
            minute,
            "qq:group:sim",
            "qq:user:group",
            "群里连续刷屏，消息一条接一条！！！",
            burst_count=5,
            image_or_sticker_ratio=0.5,
        )
        for minute in range(8 * 60, 23 * 60, 5)
    )
    owner_events = tuple(
        ScenarioEvent(
            minute,
            "qq:dm:owner",
            "qq:user:owner",
            "主公连续聊了几个感兴趣的话题，好耶！",
            burst_count=3,
            is_owner_dm=True,
            is_direct_call=True,
            interest_hit_score=72.0,
        )
        for minute in (8 * 60, 12 * 60, 16 * 60, 20 * 60, 23 * 60)
    )
    recovery_events = tuple(
        ScenarioEvent(
            minute,
            "qq:group:sim",
            "qq:user:group",
            "白天高负载讨论，大家消息很多！！！",
            burst_count=4,
            engaged=True,
        )
        for minute in range(17 * 60, 20 * 60, 15)
    )
    return {
        "balanced_chat": Scenario(
            "balanced_chat",
            "日常群聊与少量主人私聊，观察常态回弹",
            balanced_events,
            "qq:group:sim",
            "qq:user:group",
        ),
        "group_spam": Scenario(
            "group_spam",
            "白天高频群聊刷屏，观察精力与社交电量下探",
            group_spam_events,
            "qq:group:sim",
            "qq:user:group",
        ),
        "owner_dm_burst": Scenario(
            "owner_dm_burst",
            "主人私聊多轮高兴趣对话，观察主人私聊边界",
            owner_events,
            "qq:dm:owner",
            "qq:user:owner",
            sample_is_owner_dm=True,
        ),
        "night_recovery": Scenario(
            "night_recovery",
            "傍晚短时高负载后进入长夜静默，观察休眠恢复",
            recovery_events,
            "qq:group:sim",
            "qq:user:group",
        ),
    }


SCENARIOS = _build_scenarios()


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value <= 0:
        raise argparse.ArgumentTypeError("必须是正整数")
    return value


def _resolve_kernel_mode(raw: str | None) -> str:
    cleaned = (raw or "dual_scale").strip().lower()
    if cleaned not in VALID_KERNEL_MODES:
        raise ValueError(f"非法 --kernel-mode {raw!r}，可选: {', '.join(VALID_KERNEL_MODES)}")
    return cleaned


def _resolve_timezone(name: str) -> tzinfo:
    cleaned = (name or "UTC").strip()
    if cleaned.upper() == "UTC":
        return UTC
    try:
        return ZoneInfo(cleaned)
    except ZoneInfoNotFoundError as exc:
        fixed_offsets = {"Asia/Shanghai": 8, "Asia/Tokyo": 9, "Asia/Singapore": 8}
        if cleaned in fixed_offsets:
            return timezone(timedelta(hours=fixed_offsets[cleaned]), name=cleaned)
        raise ValueError(f"无法加载时区: {cleaned}") from exc


def _parse_start_ts(raw: str | None, timezone: tzinfo) -> int:
    if not raw:
        return int(time.time())
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"无法解析 --start-ts: {raw}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone)
    return int(parsed.timestamp())


def _event_timestamp(start_ts: int, minute_of_day: int, day: int, timezone: tzinfo) -> int:
    local_start = datetime.fromtimestamp(start_ts, timezone)
    day_start = local_start.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=day)
    event_dt = day_start + timedelta(minutes=minute_of_day)
    return int(event_dt.timestamp())


def _local_parts(ts: int, timezone: tzinfo) -> tuple[int, int]:
    local_dt = datetime.fromtimestamp(ts, timezone)
    return local_dt.hour, local_dt.minute


def _signal_from_event(event: ScenarioEvent, ts: int, timezone: tzinfo) -> PhysicalSignal:
    hour, _ = _local_parts(ts, timezone)
    return PhysicalSignal(
        session_id=event.session_id,
        user_id=event.user_id,
        text=event.text,
        now_ts=ts,
        local_hour=hour,
        burst_count=event.burst_count,
        interest_hit_score=event.interest_hit_score,
        image_or_sticker_ratio=event.image_or_sticker_ratio,
        is_owner_dm=event.is_owner_dm,
        is_public_channel=event.is_public_channel,
        is_direct_call=event.is_direct_call,
    )


def _sample_signal(scenario: Scenario, ts: int, timezone: tzinfo) -> PhysicalSignal:
    hour, _ = _local_parts(ts, timezone)
    return PhysicalSignal(
        session_id=scenario.sample_session_id,
        user_id=scenario.sample_user_id,
        text="状态采样",
        now_ts=ts,
        local_hour=hour,
        is_owner_dm=scenario.sample_is_owner_dm,
        is_public_channel=scenario.sample_is_public_channel,
    )


def _initial_state(engine: StateEngine, start_ts: int) -> None:
    state = engine.get_state()
    state.last_active_ts = start_ts
    state.updated_at = start_ts
    state.satiety_updated_at = start_ts
    state.activity_mode_since = start_ts
    engine.save_state(state)


def _bucket(value: float) -> str:
    bounded = max(0.0, min(100.0, float(value)))
    if bounded >= 100.0:
        return "80-100"
    lower = int(bounded // 20) * 20
    return f"{lower}-{lower + 20}"


def _bucket_mood_fast(value: float) -> str:
    bounded = max(MOOD_FAST_MIN, min(MOOD_FAST_MAX, float(value)))
    if bounded >= MOOD_FAST_MAX:
        return MOOD_FAST_BUCKET_LABELS[-1]
    idx = int((bounded - MOOD_FAST_MIN) // 8.0)
    idx = max(0, min(len(MOOD_FAST_BUCKET_LABELS) - 1, idx))
    return MOOD_FAST_BUCKET_LABELS[idx]


def _summarize_values(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"min": 0.0, "max": 0.0, "mean": 0.0, "distribution": {}}
    distribution = Counter(_bucket(value) for value in values)
    return {
        "min": round(min(values), 3),
        "max": round(max(values), 3),
        "mean": round(sum(values) / len(values), 3),
        "distribution": {
            label: distribution.get(label, 0)
            for label in ("0-20", "20-40", "40-60", "60-80", "80-100")
        },
    }


def _summarize_mood_fast_values(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"min": 0.0, "max": 0.0, "mean": 0.0, "distribution": {}}
    distribution = Counter(_bucket_mood_fast(value) for value in values)
    return {
        "min": round(min(values), 3),
        "max": round(max(values), 3),
        "mean": round(sum(values) / len(values), 3),
        "distribution": {label: distribution.get(label, 0) for label in MOOD_FAST_BUCKET_LABELS},
    }


def _has_invalid_bounds(states: list[GlobalStateSnapshot]) -> bool:
    for st in states:
        for attr in ("mood", "mood_slow", "energy", "social_battery", "satiety"):
            val = float(getattr(st, attr))
            if math.isnan(val) or math.isinf(val) or val < -1e-6 or val > 100.0 + 1e-6:
                return True
        fast_val = float(st.mood_fast)
        if (
            math.isnan(fast_val)
            or math.isinf(fast_val)
            or fast_val < MOOD_FAST_MIN - 1e-6
            or fast_val > MOOD_FAST_MAX + 1e-6
        ):
            return True
    return False


def _diagnose(states: list[GlobalStateSnapshot], levels: list[str]) -> list[str]:
    diagnostics: list[str] = []
    if _has_invalid_bounds(states):
        diagnostics.append("state_out_of_bounds_or_nan")
    for name in ("mood", "energy", "social_battery", "satiety"):
        values = [float(getattr(state, name)) for state in states]
        if not values:
            continue
        value_range = max(values) - min(values)
        low_ratio = sum(value <= 5.0 for value in values) / len(values)
        high_ratio = sum(value >= 95.0 for value in values) / len(values)
        if value_range < 2.0:
            diagnostics.append(f"{name}_range_too_narrow")
        if low_ratio >= 0.8:
            diagnostics.append(f"{name}_near_zero_clamp")
        if high_ratio >= 0.8:
            diagnostics.append(f"{name}_near_full_clamp")
    unique_levels = sorted(set(levels))
    if len(unique_levels) <= 1 and unique_levels:
        diagnostics.append(f"p_level_dead_zone:{unique_levels[0]}")
    return diagnostics or ["none"]


def _summarize_activity_modes(states: list[GlobalStateSnapshot]) -> tuple[dict[str, int], int]:
    counts_raw = Counter(state.activity_mode for state in states)
    counts: dict[str, int] = {mode: counts_raw.get(mode, 0) for mode in ACTIVITY_MODES}
    for extra_mode, extra_count in sorted(counts_raw.items()):
        if extra_mode not in counts:
            counts[extra_mode] = extra_count
    transitions = sum(
        1
        for prev, curr in zip(states, states[1:], strict=False)
        if prev.activity_mode != curr.activity_mode
    )
    return counts, transitions


def run_scenario(
    scenario: Scenario,
    *,
    persona: str,
    knobs: PresetKnobs,
    cue_overrides: dict[str, tuple[str, ...]],
    start_ts: int,
    days: int,
    step_minutes: int,
    seed: int,
    timezone: tzinfo,
    kernel_mode: str = "dual_scale",
) -> dict[str, Any]:
    resolved_mode = _resolve_kernel_mode(kernel_mode)
    end_ts = int((datetime.fromtimestamp(start_ts, timezone) + timedelta(days=days)).timestamp())
    step_seconds = step_minutes * 60
    event_by_ts: dict[int, list[ScenarioEvent]] = defaultdict(list)
    for day in range(days + 1):
        for event in scenario.events:
            event_ts = _event_timestamp(start_ts, event.minute_of_day, day, timezone)
            if start_ts <= event_ts < end_ts:
                event_by_ts[event_ts].append(event)

    sample_times: list[int] = []
    cursor = start_ts
    while cursor < end_ts:
        sample_times.append(cursor)
        cursor += step_seconds
    sample_set = set(sample_times)
    timeline = sorted(sample_set | set(event_by_ts))

    with TemporaryDirectory(prefix="muai_state_sim_") as temp_dir:
        db = SQLiteDatabase(Path(temp_dir) / "memory.db")
        try:
            engine = StateEngine(
                db,
                knobs=knobs,
                cue_overrides=cue_overrides,
                rng=random.Random(seed),
                clock=lambda: float(start_ts),
                state_kernel_mode=resolved_mode,
            )
            _initial_state(engine, start_ts)
            states: list[GlobalStateSnapshot] = []
            levels: list[str] = []
            event_count = 0
            for ts in timeline:
                hour, minute = _local_parts(ts, timezone)
                if ts != start_ts:
                    engine.advance_time(
                        ts,
                        local_hour=hour,
                        local_minute=minute,
                        update_last_active=False,
                    )
                for event in event_by_ts.get(ts, []):
                    engine.observe_signal(
                        _signal_from_event(event, ts, timezone),
                        engaged=event.engaged,
                    )
                    event_count += 1
                if ts in sample_set:
                    state = engine.get_state()
                    states.append(state)
                    levels.append(
                        engine.synthesize_tone_cue(
                            _sample_signal(scenario, ts, timezone),
                            commit_last_cue=False,
                        ).level
                    )
        finally:
            db.close()

    state_summary: dict[str, Any] = {
        "mood": _summarize_values([float(state.mood) for state in states]),
    }
    if resolved_mode == "dual_scale":
        state_summary["mood_fast"] = _summarize_mood_fast_values(
            [float(state.mood_fast) for state in states]
        )
        state_summary["mood_slow"] = _summarize_values([float(state.mood_slow) for state in states])
    for name in ("energy", "social_battery", "satiety"):
        state_summary[name] = _summarize_values([float(getattr(state, name)) for state in states])

    activity_mode_counts, activity_mode_transitions = _summarize_activity_modes(states)
    level_counts = Counter(levels)
    denominator = max(1, len(levels))
    level_ratio = {key: round(level_counts.get(key, 0) / denominator, 4) for key in P_LEVEL_KEYS}
    return {
        "scenario": scenario.name,
        "description": scenario.description,
        "persona": persona,
        "kernel_mode": resolved_mode,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "days": days,
        "step_minutes": step_minutes,
        "sample_count": len(states),
        "event_count": event_count,
        "activity_mode_counts": activity_mode_counts,
        "activity_mode_transitions": activity_mode_transitions,
        "state_distribution": state_summary,
        "p_level_counts": {key: level_counts.get(key, 0) for key in P_LEVEL_KEYS},
        "p_level_ratio": level_ratio,
        "diagnostics": _diagnose(states, levels),
    }


def compare_scenario_kernels(
    legacy_result: Mapping[str, Any],
    dual_scale_result: Mapping[str, Any],
    *,
    thresholds: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """对比同一剧本在 legacy 与 dual_scale 下的 P1–P7 分布偏移、死区与档位切换差值。"""
    active_thresholds = dict(DEFAULT_COMPARE_THRESHOLDS)
    if thresholds is not None:
        active_thresholds.update(thresholds)

    max_l1 = float(active_thresholds["max_p_level_l1_shift"])
    max_single = float(active_thresholds["max_single_p_level_delta"])
    require_no_new_dead_zone = bool(active_thresholds["require_no_new_dead_zone"])

    legacy_ratios = legacy_result.get("p_level_ratio", {})
    dual_ratios = dual_scale_result.get("p_level_ratio", {})
    p_level_ratio_delta = {
        key: round(float(dual_ratios.get(key, 0.0)) - float(legacy_ratios.get(key, 0.0)), 4)
        for key in P_LEVEL_KEYS
    }
    p_level_l1_shift = round(sum(abs(delta) for delta in p_level_ratio_delta.values()), 4)
    transition_delta = int(dual_scale_result.get("activity_mode_transitions", 0)) - int(
        legacy_result.get("activity_mode_transitions", 0)
    )

    failures: list[str] = []
    dual_diags = set(dual_scale_result.get("diagnostics", ()))
    legacy_diags = set(legacy_result.get("diagnostics", ()))

    if "state_out_of_bounds_or_nan" in dual_diags:
        failures.append("state_out_of_bounds_or_nan")
    if p_level_l1_shift > max_l1:
        failures.append(f"p_level_l1_shift_exceeded:{p_level_l1_shift:.4f}>{max_l1:.4f}")
    for key, delta in p_level_ratio_delta.items():
        if abs(delta) > max_single:
            failures.append(f"single_p_level_delta_exceeded:{key}:{delta:+.4f}")
    if require_no_new_dead_zone:
        legacy_dead_zones = {d for d in legacy_diags if d.startswith("p_level_dead_zone:")}
        dual_dead_zones = {d for d in dual_diags if d.startswith("p_level_dead_zone:")}
        for dz in sorted(dual_dead_zones - legacy_dead_zones):
            failures.append(f"new_dead_zone:{dz}")

    return {
        "scenario": str(dual_scale_result.get("scenario") or legacy_result.get("scenario") or ""),
        "legacy": dict(legacy_result),
        "dual_scale": dict(dual_scale_result),
        "p_level_ratio_delta": p_level_ratio_delta,
        "p_level_l1_shift": p_level_l1_shift,
        "transition_delta": transition_delta,
        "failures": failures,
        "passed": len(failures) == 0,
    }


def _candidate_personas_from_instance_id(active_instance_id: str) -> list[str]:
    cleaned = (active_instance_id or "").strip()
    if not cleaned:
        return []
    candidates: list[str] = [cleaned]
    if cleaned.endswith("_main") and len(cleaned) > len("_main"):
        candidates.append(cleaned[: -len("_main")])
    prefix = cleaned.split("_", 1)[0].strip()
    if prefix:
        candidates.append(prefix)
    deduped: list[str] = []
    for item in candidates:
        if item and item not in deduped:
            deduped.append(item)
    return deduped


def _resolve_persona_preset(
    raw_persona: str | None,
    *,
    personas_dir: Path | None = None,
    fixture_personas_dir: Path | None = None,
    active_instance_id: str | None = None,
) -> PresetData:
    prod_dir = personas_dir if personas_dir is not None else (ROOT / "personas")
    fix_dir = (
        fixture_personas_dir if fixture_personas_dir is not None else DEFAULT_FIXTURE_PERSONAS_DIR
    )
    unused_instances = ROOT / "runtime" / "state_simulator_instances"
    prod_manager = InstanceManager(prod_dir, unused_instances)
    fixture_manager = InstanceManager(fix_dir, unused_instances)

    if raw_persona is not None and raw_persona.strip():
        explicit = raw_persona.strip()
        explicit_path = Path(explicit)
        if explicit_path.is_file() or (explicit_path / "persona.md").is_file():
            return prod_manager.preview(explicit_path)
        try:
            return prod_manager.preview(explicit)
        except FileNotFoundError:
            if (fix_dir / explicit / "persona.md").is_file():
                return fixture_manager.preview(explicit)
            raise

    resolved_instance_id = (
        active_instance_id if active_instance_id is not None else Settings().active_instance_id
    )
    for candidate in _candidate_personas_from_instance_id(resolved_instance_id):
        if (prod_dir / candidate / "persona.md").is_file():
            return prod_manager.preview(candidate)

    available_prod = prod_manager.list_presets()
    if available_prod:
        return prod_manager.preview(available_prod[0])

    return fixture_manager.preview(DEFAULT_FIXTURE_PERSONA_ID)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario_positional", nargs="?", help="剧本名称，省略时运行全部标准剧本")
    parser.add_argument(
        "--persona",
        default=None,
        help="人设目录名或 persona.md 路径（省略时按 ACTIVE_INSTANCE_ID 或测试夹具解析）",
    )
    parser.add_argument("--scenario", "--script", dest="scenario", help="剧本名称或 all")
    parser.add_argument("--days", type=_positive_int, default=7, help="仿真天数")
    parser.add_argument("--step-minutes", type=_positive_int, default=30, help="采样步长，单位分钟")
    parser.add_argument("--start-ts", help="起始 Unix 时间戳或 ISO-8601 时间")
    parser.add_argument("--seed", type=int, default=42, help="随机种子")
    parser.add_argument("--timezone", default="UTC", help="IANA 时区名，例如 UTC 或 Asia/Shanghai")
    parser.add_argument(
        "--kernel-mode",
        choices=VALID_KERNEL_MODES,
        default="dual_scale",
        help="状态内核模式：dual_scale（默认）或 legacy",
    )
    parser.add_argument(
        "--compare-kernels",
        action="store_true",
        help="以相同剧本、天数、步长与种子对比 legacy 与 dual_scale 并执行容差门禁验收",
    )
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="显式声明纯离线仿真模式（本工具默认即为 100%% 离线）",
    )
    parser.add_argument("--list-scenarios", action="store_true", help="列出标准剧本后退出")
    return parser


def _resolve_scenario_names(raw: str | None) -> list[str]:
    name = (raw or "all").strip().lower()
    name = SCENARIO_ALIASES.get(name, name)
    if name == "all":
        return list(CANONICAL_SCENARIOS)
    if name not in SCENARIOS:
        available = ", ".join(("all", *CANONICAL_SCENARIOS, *sorted(SCENARIO_ALIASES)))
        raise ValueError(f"未知剧本 {raw!r}，可选: {available}")
    return [name]


def main(argv: list[str] | None = None) -> int:
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.list_scenarios:
        for name in CANONICAL_SCENARIOS:
            print(f"{name}\t{SCENARIOS[name].description}")
        return 0
    try:
        tz = _resolve_timezone(args.timezone)
        start_ts = _parse_start_ts(args.start_ts, tz)
        scenario_names = _resolve_scenario_names(args.scenario or args.scenario_positional)
        kernel_mode = _resolve_kernel_mode(args.kernel_mode)
        preset = _resolve_persona_preset(args.persona)

        if args.compare_kernels:
            thresholds = dict(DEFAULT_COMPARE_THRESHOLDS)
            comparisons: list[dict[str, Any]] = []
            for index, name in enumerate(scenario_names):
                scenario_seed = args.seed + index
                legacy_res = run_scenario(
                    SCENARIOS[name],
                    persona=preset.preset_id,
                    knobs=preset.knobs,
                    cue_overrides=preset.cue_overrides,
                    start_ts=start_ts,
                    days=args.days,
                    step_minutes=args.step_minutes,
                    seed=scenario_seed,
                    timezone=tz,
                    kernel_mode="legacy",
                )
                dual_res = run_scenario(
                    SCENARIOS[name],
                    persona=preset.preset_id,
                    knobs=preset.knobs,
                    cue_overrides=preset.cue_overrides,
                    start_ts=start_ts,
                    days=args.days,
                    step_minutes=args.step_minutes,
                    seed=scenario_seed,
                    timezone=tz,
                    kernel_mode="dual_scale",
                )
                comparisons.append(
                    compare_scenario_kernels(legacy_res, dual_res, thresholds=thresholds)
                )

            all_passed = all(bool(item["passed"]) for item in comparisons)
            compare_payload = {
                "schema_version": 2,
                "mode": "compare_kernels",
                "persona": preset.preset_id,
                "timezone": args.timezone,
                "seed": args.seed,
                "days": args.days,
                "step_minutes": args.step_minutes,
                "thresholds": thresholds,
                "comparisons": comparisons,
                "passed": all_passed,
            }
            if args.json:
                json.dump(compare_payload, sys.stdout, ensure_ascii=False, indent=2)
                sys.stdout.write("\n")
            else:
                print(
                    f"mode=compare_kernels persona={preset.preset_id} timezone={args.timezone} "
                    f"seed={args.seed} days={args.days} step_minutes={args.step_minutes} "
                    f"passed={all_passed}"
                )
                for item in comparisons:
                    failures_str = ",".join(item["failures"]) if item["failures"] else "none"
                    print(
                        f"[{item['scenario']}] passed={item['passed']} "
                        f"l1_shift={item['p_level_l1_shift']:.4f} "
                        f"transition_delta={item['transition_delta']:+d} "
                        f"failures={failures_str}"
                    )
            return 0 if all_passed else 2

        results = [
            run_scenario(
                SCENARIOS[name],
                persona=preset.preset_id,
                knobs=preset.knobs,
                cue_overrides=preset.cue_overrides,
                start_ts=start_ts,
                days=args.days,
                step_minutes=args.step_minutes,
                seed=args.seed + index,
                timezone=tz,
                kernel_mode=kernel_mode,
            )
            for index, name in enumerate(scenario_names)
        ]
    except (FileNotFoundError, ValueError) as exc:
        print(f"simulate_state: {exc}", file=sys.stderr)
        return 2

    payload = {
        "schema_version": 1,
        "persona": preset.preset_id,
        "timezone": args.timezone,
        "seed": args.seed,
        "results": results,
    }
    if args.json:
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return 0
    print(
        f"persona={preset.preset_id} kernel_mode={kernel_mode} "
        f"timezone={args.timezone} seed={args.seed}"
    )
    for result in results:
        print(
            f"[{result['scenario']}] kernel={result['kernel_mode']} "
            f"samples={result['sample_count']} events={result['event_count']} "
            f"transitions={result['activity_mode_transitions']} "
            f"diagnostics={','.join(result['diagnostics'])}"
        )
        for name, summary in result["state_distribution"].items():
            print(
                f"  {name}: min={summary['min']} max={summary['max']} mean={summary['mean']} "
                f"distribution={summary['distribution']}"
            )
        print(f"  activity_mode_counts={result['activity_mode_counts']}")
        print(f"  p_level_ratio={result['p_level_ratio']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
