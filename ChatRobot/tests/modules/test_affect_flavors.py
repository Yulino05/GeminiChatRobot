"""8 维拟真人类情绪味道纯计算子内核全量离线单元测试。"""

from __future__ import annotations

import json
import math
import random
import re
import unittest
from dataclasses import dataclass

import tests  # noqa: F401
from core.persona.affect_flavors import (
    AFFECT_PROTOTYPE_ANCHORS,
    ANGRY_OWNER_SINGLE_DELTA_CAP,
    BUBBLE_DELAY_SCALE_CALM,
    BUBBLE_DELAY_SCALE_DEFAULT,
    BUBBLE_DELAY_SCALE_FAST,
    CHAIN_ID_ANGRY_OWNER,
    CHAIN_ID_HURT,
    CHAIN_ID_POSITIVE_AFTERGLOW,
    CHAIN_SPECS,
    FLAVOR_POLARITY,
    HABITUATION_MIN_FACTOR,
    HIGH_INTENSITY_THRESHOLD,
    INTENSITY_CLEAR_THRESHOLD,
    MAX_ACTIVE_CHAINS,
    MAX_ACTIVE_FLAVORS,
    MAX_AFFECT_CUE_CHARS,
    MAX_AFFECT_JSON_BYTES,
    VALID_FLAVOR_IDS,
    ActiveFlavor,
    AffectExpressionBundle,
    AffectReadonlySummary,
    AffectStimulus,
    FlavorKind,
    FlavorPolarity,
    FlavorStateSnapshot,
    advance_flavors,
    apply_affect_stimuli,
    build_affect_readonly_summary,
    deserialize_flavor_snapshot,
    detect_farewell_closure,
    extract_affect_stimuli,
    parse_flavor_snapshot_strict,
    render_affect_expression,
    resolve_chain_spec,
    serialize_flavor_snapshot,
)

_FORBIDDEN_PROMPT_RE = re.compile(
    r"[0-9０-９]"
    r"|\b(?:joy_smug|warm_cozy|flustered|excited|hurt_chain|angry|worried|down_guilty"
    r"|moderate|cooling|afterglow|softened|longing|tidal|chain|owner|external"
    r"|intensity|ttl|ema|ptsd|id|ego|superego)\b"
    r"|(?:抑郁症?|焦虑症|双相|多巴胺|血清素|皮质醇|依恋障碍|边缘型|创伤应激|神经质|本我|自我|超我)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _FakePrototypeMatch:
    label: str
    score: float
    matched_index: int = 0
    match_mode: str = "vector"


class TestAffectFlavorsKernel(unittest.TestCase):
    def test_eight_flavors_and_three_declarative_chains_metadata(self) -> None:
        self.assertEqual(len(VALID_FLAVOR_IDS), 8)
        positives = {fid for fid, pol in FLAVOR_POLARITY.items() if pol is FlavorPolarity.POSITIVE}
        negatives = {fid for fid, pol in FLAVOR_POLARITY.items() if pol is FlavorPolarity.NEGATIVE}
        self.assertEqual(positives, {"joy_smug", "warm_cozy", "flustered", "excited"})
        self.assertEqual(negatives, {"hurt_chain", "angry", "worried", "down_guilty"})

        # 3 条声明式表驱动阶段链与优先级
        self.assertEqual(
            set(CHAIN_SPECS.keys()),
            {CHAIN_ID_ANGRY_OWNER, CHAIN_ID_HURT, CHAIN_ID_POSITIVE_AFTERGLOW},
        )
        self.assertEqual(CHAIN_SPECS[CHAIN_ID_ANGRY_OWNER].priority, 3)
        self.assertEqual(CHAIN_SPECS[CHAIN_ID_HURT].priority, 2)
        self.assertEqual(CHAIN_SPECS[CHAIN_ID_POSITIVE_AFTERGLOW].priority, 1)

        # resolve_chain_spec 严格区分 angry(owner) 与 angry(external)
        self.assertIsNotNone(resolve_chain_spec("angry", "owner"))
        self.assertIsNone(resolve_chain_spec("angry", "external"))
        self.assertIsNotNone(resolve_chain_spec("hurt_chain", "owner"))
        self.assertIsNotNone(resolve_chain_spec("joy_smug", "owner"))
        self.assertIsNone(resolve_chain_spec("flustered", "owner"))

    def test_table_driven_chain_1_angry_owner_3h_cooling_and_cooldown(self) -> None:
        t0 = 1_700_000_000
        # 单次普通刺激受 ANGRY_OWNER_SINGLE_DELTA_CAP <= 0.55 限制，不能直达 0.65 中度阈值
        snap1 = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("angry", delta=0.95, target_scope="owner"),),
            now_ts=t0,
        )
        self.assertEqual(len(snap1.active), 1)
        f1 = snap1.active[0]
        self.assertEqual(f1.kind, FlavorKind.TIDAL)
        self.assertEqual(f1.stage, "mild")
        self.assertLess(f1.intensity, HIGH_INTENSITY_THRESHOLD)
        self.assertAlmostEqual(f1.intensity, math.tanh(ANGRY_OWNER_SINGLE_DELTA_CAP), places=4)

        # 短时连续踩线跨 0.65 升级为 3h 退烧链（0–90m moderate -> 90m–3h cooling -> 3h 硬 TTL + 120m 冷却）
        snap2 = apply_affect_stimuli(
            snap1,
            (AffectStimulus("angry", delta=0.55, target_scope="owner"),),
            now_ts=t0 + 60,
        )
        self.assertEqual(len(snap2.active), 1)
        f2 = snap2.active[0]
        self.assertEqual(f2.kind, FlavorKind.CHAIN)
        self.assertEqual(f2.stage, "moderate")
        self.assertGreaterEqual(f2.intensity, HIGH_INTENSITY_THRESHOLD)
        chain_start = f2.started_at
        self.assertEqual(f2.expires_at, chain_start + 3 * 3600)

        # 89 分钟仍在 moderate
        at_89m = advance_flavors(snap2, chain_start + 89 * 60)
        self.assertEqual(at_89m.active[0].stage, "moderate")

        # 90 分钟精确跃迁到 cooling
        at_90m = advance_flavors(snap2, chain_start + 90 * 60)
        self.assertEqual(at_90m.active[0].stage, "cooling")
        self.assertLess(at_90m.active[0].intensity, HIGH_INTENSITY_THRESHOLD)

        # 满 3h 确定性硬 TTL 归零并进入 120m 链冷却
        at_3h = advance_flavors(snap2, chain_start + 3 * 3600)
        self.assertEqual(at_3h.active, ())
        cd_map = dict(at_3h.cooldowns)
        self.assertEqual(cd_map.get(CHAIN_ID_ANGRY_OWNER), chain_start + 3 * 3600 + 120 * 60)

        # 冷却期内连续触发仍锁定在潮汐轻度，不可再次开启退烧链
        cd_try1 = apply_affect_stimuli(
            at_3h,
            (AffectStimulus("angry", delta=0.55, target_scope="owner"),),
            now_ts=chain_start + 3 * 3600 + 600,
        )
        cd_try2 = apply_affect_stimuli(
            cd_try1,
            (AffectStimulus("angry", delta=0.55, target_scope="owner"),),
            now_ts=chain_start + 3 * 3600 + 660,
        )
        self.assertEqual(cd_try2.active[0].kind, FlavorKind.TIDAL)

    def test_table_driven_chain_2_hurt_chain_18h_stages_and_6h_cooldown(self) -> None:
        t0 = 1_700_010_000
        snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("hurt_chain", delta=0.55, target_scope="owner"),),
            now_ts=t0,
        )
        self.assertEqual(len(snap.active), 1)
        self.assertEqual(snap.active[0].kind, FlavorKind.CHAIN)
        self.assertEqual(snap.active[0].stage, "hurt")
        self.assertEqual(snap.active[0].expires_at, t0 + 18 * 3600)

        # 0-4h hurt, 4-10h softened, 10-18h longing, 18h expired + 6h cooldown
        self.assertEqual(advance_flavors(snap, t0 + 4 * 3600 - 1).active[0].stage, "hurt")
        self.assertEqual(advance_flavors(snap, t0 + 4 * 3600).active[0].stage, "softened")
        self.assertEqual(advance_flavors(snap, t0 + 10 * 3600 - 1).active[0].stage, "softened")
        self.assertEqual(advance_flavors(snap, t0 + 10 * 3600).active[0].stage, "longing")
        self.assertEqual(advance_flavors(snap, t0 + 18 * 3600 - 1).active[0].stage, "longing")

        expired = advance_flavors(snap, t0 + 18 * 3600)
        self.assertEqual(expired.active, ())
        self.assertEqual(dict(expired.cooldowns).get(CHAIN_ID_HURT), t0 + 24 * 3600)

        # 6h 冷却期内无法重新触发 hurt_chain
        blocked = apply_affect_stimuli(
            expired,
            (AffectStimulus("hurt_chain", delta=0.60, target_scope="owner"),),
            now_ts=t0 + 20 * 3600,
        )
        self.assertEqual(blocked.active, ())

        # 冷却结束后恢复允许触发
        allowed = apply_affect_stimuli(
            expired,
            (AffectStimulus("hurt_chain", delta=0.60, target_scope="owner"),),
            now_ts=t0 + 24 * 3600 + 1,
        )
        self.assertEqual(len(allowed.active), 1)
        self.assertEqual(allowed.active[0].flavor_id, "hurt_chain")

    def test_table_driven_chain_3_positive_afterglow_4h_stages_and_90m_cooldown(self) -> None:
        t0 = 1_700_020_000
        # 强正向刺激（I >= 0.65）切入 4h 正向余温链：0-45m peak -> 45m-4h afterglow -> 4h 归零 + 90m 冷却
        snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("joy_smug", delta=0.90),),
            now_ts=t0,
        )
        self.assertEqual(len(snap.active), 1)
        self.assertEqual(snap.active[0].kind, FlavorKind.CHAIN)
        self.assertEqual(snap.active[0].stage, "peak")
        self.assertEqual(snap.active[0].expires_at, t0 + 4 * 3600)

        self.assertEqual(advance_flavors(snap, t0 + 45 * 60 - 1).active[0].stage, "peak")
        self.assertEqual(advance_flavors(snap, t0 + 45 * 60).active[0].stage, "afterglow")
        expired = advance_flavors(snap, t0 + 4 * 3600)
        self.assertEqual(expired.active, ())
        self.assertEqual(
            dict(expired.cooldowns).get(CHAIN_ID_POSITIVE_AFTERGLOW),
            t0 + 4 * 3600 + 90 * 60,
        )

    def test_single_chain_mutual_exclusion_and_max_active_flavors_invariants(self) -> None:
        t0 = 1_700_030_000
        # 1) 先开启正向余温链 (priority=1)
        snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("excited", delta=0.95),),
            now_ts=t0,
        )
        self.assertEqual(snap.active[0].kind, FlavorKind.CHAIN)

        # 2) hurt_chain (priority=2) 进入时取代链槽位，确保同时活跃 CHAIN <= 1 且总数 <= 2
        snap = apply_affect_stimuli(
            snap,
            (AffectStimulus("hurt_chain", delta=0.55),),
            now_ts=t0 + 30,
        )
        chains = [f for f in snap.active if f.kind is FlavorKind.CHAIN]
        self.assertEqual(len(chains), MAX_ACTIVE_CHAINS)
        self.assertEqual(chains[0].flavor_id, "hurt_chain")
        self.assertLessEqual(len(snap.active), MAX_ACTIVE_FLAVORS)

        # 3) hurt_chain 活跃期间再给强正向刺激，不得开启第二条链
        snap = apply_affect_stimuli(
            snap,
            (AffectStimulus("joy_smug", delta=0.95),),
            now_ts=t0 + 60,
        )
        chains = [f for f in snap.active if f.kind is FlavorKind.CHAIN]
        self.assertEqual(len(chains), 1)
        self.assertEqual(chains[0].flavor_id, "hurt_chain")
        self.assertLessEqual(len(snap.active), MAX_ACTIVE_FLAVORS)

        # 4) 连续两次 angry(owner) 升至中度退烧链 (priority=3) 胜出，且清空所有 POSITIVE 味道
        snap = apply_affect_stimuli(
            snap,
            (AffectStimulus("angry", delta=0.55, target_scope="owner"),),
            now_ts=t0 + 120,
        )
        snap = apply_affect_stimuli(
            snap,
            (AffectStimulus("angry", delta=0.55, target_scope="owner"),),
            now_ts=t0 + 180,
        )
        chains = [f for f in snap.active if f.kind is FlavorKind.CHAIN]
        self.assertEqual(len(chains), 1)
        self.assertEqual(chains[0].flavor_id, "angry")
        self.assertEqual(chains[0].stage, "moderate")
        self.assertFalse(any(f.polarity is FlavorPolarity.POSITIVE for f in snap.active))

    def test_moderate_angry_owner_excludes_positive_and_cooling_allows_soothing_conversion(
        self,
    ) -> None:
        t0 = 1_700_040_000
        # 已有积极情绪 + 连续两次对人生气 -> 积极味道被强制清除
        snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("joy_smug", delta=0.55),),
            now_ts=t0,
        )
        snap = apply_affect_stimuli(
            snap,
            (AffectStimulus("angry", delta=0.55, target_scope="owner"),),
            now_ts=t0 + 10,
        )
        snap = apply_affect_stimuli(
            snap,
            (AffectStimulus("angry", delta=0.55, target_scope="owner"),),
            now_ts=t0 + 20,
        )
        self.assertEqual(len(snap.active), 1)
        self.assertEqual(snap.active[0].stage, "moderate")

        # 中度生气期间普通顺毛与积极刺激均无效，不产出积极复合
        sooth_fail = apply_affect_stimuli(
            snap,
            (AffectStimulus("warm_cozy", delta=0.50, is_soothing=True),),
            now_ts=t0 + 120,
        )
        self.assertEqual(len(sooth_fail.active), 1)
        self.assertEqual(sooth_fail.active[0].flavor_id, "angry")
        self.assertEqual(sooth_fail.active[0].stage, "moderate")

        # 90m 后进入 cooling 段解除互斥，顺毛可转化为 flustered / warm_cozy
        cooling = advance_flavors(sooth_fail, snap.active[0].started_at + 90 * 60)
        self.assertEqual(cooling.active[0].stage, "cooling")
        soothed = apply_affect_stimuli(
            cooling,
            (AffectStimulus("warm_cozy", delta=0.35, is_soothing=True),),
            now_ts=snap.active[0].started_at + 90 * 60 + 60,
        )
        active_ids = {f.flavor_id for f in soothed.active}
        self.assertIn("flustered", active_ids)
        self.assertNotIn("angry", active_ids)

        # 中度生气期间真诚道歉可压低至 cooling
        apologized = apply_affect_stimuli(
            snap,
            (AffectStimulus("warm_cozy", delta=0.30, is_soothing=True, is_sincere_apology=True),),
            now_ts=t0 + 300,
        )
        angry_after = [f for f in apologized.active if f.flavor_id == "angry"]
        self.assertTrue(not angry_after or angry_after[0].stage == "cooling")

    def test_angry_external_locked_mild_30m_never_upgrades(self) -> None:
        t0 = 1_700_050_000
        snap = FlavorStateSnapshot()
        for idx in range(4):
            snap = apply_affect_stimuli(
                snap,
                (AffectStimulus("angry", delta=0.80, target_scope="external"),),
                now_ts=t0 + idx * 60,
            )
        self.assertEqual(len(snap.active), 1)
        f = snap.active[0]
        self.assertEqual(f.target_scope, "external")
        self.assertEqual(f.kind, FlavorKind.TIDAL)
        self.assertEqual(f.stage, "mild")
        self.assertLess(f.intensity, HIGH_INTENSITY_THRESHOLD)
        self.assertEqual(f.expires_at, t0 + 3 * 60 + 30 * 60)
        self.assertEqual(advance_flavors(snap, f.expires_at).active, ())

    def test_tidal_exponential_decay_and_threshold_clearing(self) -> None:
        t0 = 1_700_060_000
        snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("flustered", delta=0.45),),  # tau = 800s, ttl = 25m = 1500s
            now_ts=t0,
        )
        i0 = snap.active[0].intensity
        # 经过 800s 衰减为 i0 * e^-1
        at_tau = advance_flavors(snap, t0 + 800)
        expected = i0 * math.exp(-1.0)
        if expected >= INTENSITY_CLEAR_THRESHOLD:
            self.assertAlmostEqual(at_tau.active[0].intensity, expected, places=4)
        # 经过 1200s 低于 0.15 自动清除
        at_low = advance_flavors(snap, t0 + 1200)
        self.assertLess(i0 * math.exp(-1200.0 / 800.0), INTENSITY_CLEAR_THRESHOLD)
        self.assertEqual(at_low.active, ())

    def test_low_confidence_guard_caps_delta_and_never_triggers_or_upgrades_chains(self) -> None:
        t0 = 1_700_070_000
        # 1) 低置信度 (< 0.60) 严禁触发 hurt_chain
        no_hurt = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("hurt_chain", delta=0.80, confidence=0.40),),
            now_ts=t0,
        )
        self.assertEqual(no_hurt.active, ())

        # 2) 连续多次低置信度 angry(owner) 严禁升级为中度退烧链，且单步增量受 <= 0.25 封顶
        snap = FlavorStateSnapshot()
        for step in range(5):
            snap = apply_affect_stimuli(
                snap,
                (AffectStimulus("angry", delta=0.55, target_scope="owner", confidence=0.45),),
                now_ts=t0 + step * 30,
            )
        self.assertTrue(snap.active)
        self.assertEqual(snap.active[0].kind, FlavorKind.TIDAL)
        self.assertEqual(snap.active[0].stage, "mild")
        self.assertLess(snap.active[0].intensity, HIGH_INTENSITY_THRESHOLD)

        # 3) 低置信度高幅正向刺激严禁进入正向余温链
        pos_low = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("joy_smug", delta=1.50, confidence=0.50),),
            now_ts=t0,
        )
        self.assertEqual(len(pos_low.active), 1)
        self.assertEqual(pos_low.active[0].kind, FlavorKind.TIDAL)
        self.assertLessEqual(pos_low.active[0].intensity, math.tanh(0.25) + 1e-6)

    def test_sensory_habituation_diminishing_returns_and_exponential_recovery(self) -> None:
        t0 = 1_700_080_000
        snap = FlavorStateSnapshot()
        factors: list[float] = []
        # 在 20 分钟窗口内连续触发 6 次同味道刺激：h 严格单调递减并止步于 0.25 下限
        for idx in range(6):
            snap = apply_affect_stimuli(
                snap,
                (AffectStimulus("joy_smug", delta=0.30),),
                now_ts=t0 + idx * 60,
                habituation_window_seconds=1200,
            )
            hab_dict = {fid: fac for fid, fac, _ in snap.habituation}
            factors.append(hab_dict["joy_smug"])

        self.assertAlmostEqual(factors[0], 1.0, places=4)
        self.assertLess(factors[1], factors[0])
        self.assertLess(factors[2], factors[1])
        self.assertGreaterEqual(min(factors), HABITUATION_MIN_FACTOR)
        self.assertAlmostEqual(factors[-1], HABITUATION_MIN_FACTOR, places=2)

        # 静默 4 小时后按 tau_hab=7200s 指数恢复接近 1.0
        recovered = advance_flavors(snap, t0 + 5 * 60 + 4 * 3600)
        rec_map = {fid: fac for fid, fac, _ in recovered.habituation}
        self.assertGreater(rec_map.get("joy_smug", 1.0), 0.85)

    def test_farewell_closure_blocks_overnight_hurt_and_clears_shallow_tidal_on_reunion(
        self,
    ) -> None:
        t0 = 1_700_090_000
        self.assertTrue(detect_farewell_closure("晚安啦，我先去睡了"))
        self.assertTrue(detect_farewell_closure("先忙了回头聊"))
        self.assertTrue(detect_farewell_closure("goodnight!"))
        self.assertFalse(detect_farewell_closure("不想理你了别发消息"))
        self.assertFalse(detect_farewell_closure("今天吃什么好呢"))

        # 1) 带着浅层潮汐味道自然道别闭合
        snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("warm_cozy", delta=0.45),),
            now_ts=t0,
            owner_message_text="好啦晚安，我先去睡了",
            is_owner_turn=True,
        )
        self.assertTrue(snap.last_turn_closed_cleanly)
        self.assertEqual(snap.last_closed_at, t0)

        # 2) 隔夜静默期间 silence 负面判定严禁触发 hurt_chain 或 down_guilty(loss)
        overnight_check = apply_affect_stimuli(
            snap,
            (
                AffectStimulus("hurt_chain", delta=0.60, source="silence"),
                AffectStimulus("down_guilty", delta=0.55, source="silence", branch_hint="loss"),
            ),
            now_ts=t0 + 2 * 3600,
            is_owner_turn=False,
        )
        self.assertFalse(
            any(f.flavor_id in {"hurt_chain", "down_guilty"} for f in overnight_check.active)
        )

        # 3) >= 4h 后隔夜重逢：自然清零昨日浅层潮汐并复位闭合标记
        # 构造一个尚未过期但已过 5h 的残余浅层潮汐验证重逢清零
        shallow_leftover = FlavorStateSnapshot(
            active=(
                ActiveFlavor(
                    flavor_id="warm_cozy",
                    kind=FlavorKind.TIDAL,
                    polarity=FlavorPolarity.POSITIVE,
                    stage="active",
                    target_scope="owner",
                    started_at=t0,
                    updated_at=t0 + 5 * 3600 - 60,
                    expires_at=t0 + 5 * 3600 + 600,
                    tau_seconds=1900.0,
                    intensity=0.40,
                ),
            ),
            last_turn_closed_cleanly=True,
            last_closed_at=t0,
            silence_anchor_ts=t0,
        )
        reunion = advance_flavors(
            shallow_leftover,
            t0 + 5 * 3600,
            is_owner_reunion=True,
        )
        self.assertEqual(reunion.active, ())
        self.assertFalse(reunion.last_turn_closed_cleanly)

    def test_sleep_hours_and_offline_gap_guards_decay_old_and_never_persist_offline_flag(
        self,
    ) -> None:
        t0 = 1_700_100_000
        # 未自然道别，带着已有轻度 joy_smug 与 hurt_chain（模拟停机/OS 休眠前）
        before_gap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (
                AffectStimulus("hurt_chain", delta=0.55),
                AffectStimulus("joy_smug", delta=0.40),
            ),
            now_ts=t0,
            owner_message_text="聊到一半突然合上笔记本",
            is_owner_turn=True,
        )
        self.assertFalse(before_gap.last_turn_closed_cleanly)

        # 1) 生物钟休眠时段禁因沉默新触发 hurt_chain / down_guilty(loss)
        sleep_blocked = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (
                AffectStimulus("hurt_chain", delta=0.60, source="silence"),
                AffectStimulus("down_guilty", delta=0.55, source="silence", branch_hint="loss"),
            ),
            now_ts=t0 + 1800,
            in_sleep_hours=True,
            is_owner_turn=False,
        )
        self.assertEqual(sleep_blocked.active, ())

        # 2) 停机 8h 重启（offline_gap_detected=True 且未道别）：
        #    既有 joy_smug 过期归零、hurt_chain 按真实墙钟自然跃迁至 softened、
        #    silence_anchor_ts 重置为 now_ts，且绝不新触发 down_guilty(loss)
        t_8h = t0 + 8 * 3600
        after_8h = apply_affect_stimuli(
            before_gap,
            (AffectStimulus("down_guilty", delta=0.60, source="silence", branch_hint="loss"),),
            now_ts=t_8h,
            offline_gap_detected=True,
            is_owner_turn=False,
        )
        self.assertEqual(after_8h.silence_anchor_ts, t_8h)
        self.assertEqual(len(after_8h.active), 1)
        self.assertEqual(after_8h.active[0].flavor_id, "hurt_chain")
        self.assertEqual(after_8h.active[0].stage, "softened")

        # 3) 停机 2 天重启（offline_gap_detected=True）：旧情绪全过期归零，严禁新触发 hurt_chain
        t_2d = t0 + 48 * 3600
        after_2d = apply_affect_stimuli(
            before_gap,
            (
                AffectStimulus("hurt_chain", delta=0.65, source="silence"),
                AffectStimulus("down_guilty", delta=0.60, source="silence", branch_hint="loss"),
            ),
            now_ts=t_2d,
            offline_gap_detected=True,
            is_owner_turn=False,
        )
        self.assertEqual(after_2d.active, ())
        self.assertEqual(after_2d.silence_anchor_ts, t_2d)

        # 4) 关键接缝提醒 #3：offline_gap_detected 仅透传至 AffectReadonlySummary，绝不落盘进 JSON
        raw_json = serialize_flavor_snapshot(after_8h)
        self.assertNotIn("offline_gap_detected", raw_json)
        summary = build_affect_readonly_summary(
            after_8h,
            now_ts=t_8h,
            enabled=True,
            offline_gap_detected=True,
        )
        self.assertTrue(summary.offline_gap_detected)
        self.assertEqual(summary.dominant_polarity, "negative")
        self.assertFalse(summary.is_moderate_negative)  # softened 非初段 hurt

    def test_extract_affect_stimuli_owner_gate_external_vs_owner_and_prototype_fusion(
        self,
    ) -> None:
        # 1) 非主人私聊严格返回 ()
        self.assertEqual(
            extract_affect_stimuli("你好可爱我最喜欢你了", is_owner_dm=False),
            (),
        )

        # 2) 无 ONNX 词面规则区分 external vs owner angry
        ext_stim = extract_affect_stimuli("今天老板和甲方太奇葩了气死我了", is_owner_dm=True)
        angry_ext = [s for s in ext_stim if s.flavor_id == "angry"]
        self.assertEqual(len(angry_ext), 1)
        self.assertEqual(angry_ext[0].target_scope, "external")

        own_stim = extract_affect_stimuli("你好烦啊闭嘴别吵我", is_owner_dm=True)
        angry_own = [s for s in own_stim if s.flavor_id == "angry"]
        self.assertEqual(len(angry_own), 1)
        self.assertEqual(angry_own[0].target_scope, "owner")

        # 3) 原型匹配注入（vector 与 lexical 均支持）
        self.assertIn("angry_external", AFFECT_PROTOTYPE_ANCHORS)
        proto_stim = extract_affect_stimuli(
            "嗯嗯今天挺顺利",
            prototype_matches=(
                _FakePrototypeMatch(label="excited", score=0.82, match_mode="vector"),
                _FakePrototypeMatch(label="joy_smug", score=0.30, match_mode="vector"),
            ),
            is_owner_dm=True,
            frame_confidence=0.90,
        )
        self.assertEqual(len(proto_stim), 1)
        self.assertEqual(proto_stim[0].flavor_id, "excited")
        self.assertEqual(proto_stim[0].source, "vector")

        # 4) 道歉 / 顺毛 / 报平安 / 愧疚提取
        apol = extract_affect_stimuli("对不起刚才是我不好，摸摸头别生气啦", is_owner_dm=True)
        self.assertTrue(any(s.is_sincere_apology for s in apol))
        self.assertTrue(any(s.is_soothing for s in apol))

        reassure = extract_affect_stimuli("我没事啦已经平安到家放心吧", is_owner_dm=True)
        self.assertTrue(any(s.branch_hint == "reassurance" for s in reassure))

        guilt = extract_affect_stimuli("你说错了，记错了不是这样", is_owner_dm=True)
        self.assertTrue(
            any(s.flavor_id == "down_guilty" and s.branch_hint == "guilt" for s in guilt)
        )

    def test_render_affect_expression_yield_cue_sanitization_length_pacing_and_sticker_bias(
        self,
    ) -> None:
        t0 = 1_700_110_000
        # 1) 空快照 -> neutral 空包（0 额外字符）
        empty_bundle = render_affect_expression(FlavorStateSnapshot(), tone_cue_level="P7")
        self.assertEqual(empty_bundle.affect_cue, "")
        self.assertEqual(empty_bundle.bubble_delay_scale, BUBBLE_DELAY_SCALE_DEFAULT)
        self.assertFalse(empty_bundle.affect_disables_split)
        self.assertEqual(empty_bundle.sticker_bucket_bias, ())
        self.assertEqual(empty_bundle.length_guidance, "")

        # 2) P1 / P6 激活时强制静默让位
        excited_snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("excited", delta=0.80),),
            now_ts=t0,
        )
        for level in ("P1", "P6"):
            yielded = render_affect_expression(excited_snap, tone_cue_level=level)
            self.assertEqual(yielded.affect_cue, "")
            self.assertEqual(yielded.bubble_delay_scale, BUBBLE_DELAY_SCALE_DEFAULT)
            self.assertFalse(yielded.affect_disables_split)
            self.assertEqual(yielded.sticker_bucket_bias, ())
            self.assertEqual(yielded.yielded_reason, "tone_cue_yield")

        # 3) 高唤醒 excited：<=70 字、无数字/枚举/术语、0.85 拆泡、不禁用拆泡、last_cue_id 避重
        rng = random.Random(42)
        b1 = render_affect_expression(excited_snap, tone_cue_level="P7", rng=rng)
        self.assertIsInstance(b1, AffectExpressionBundle)
        self.assertTrue(1 <= len(b1.affect_cue) <= MAX_AFFECT_CUE_CHARS)
        self.assertIsNone(_FORBIDDEN_PROMPT_RE.search(b1.affect_cue))
        self.assertEqual(b1.bubble_delay_scale, BUBBLE_DELAY_SCALE_FAST)
        self.assertFalse(b1.affect_disables_split)
        self.assertIn("3–6 句", b1.length_guidance)
        self.assertTrue(len(b1.sticker_bucket_bias) > 0)

        b2 = render_affect_expression(
            excited_snap, tone_cue_level="P7", last_cue_id=b1.cue_id, rng=rng
        )
        self.assertNotEqual(b2.cue_id, b1.cue_id)

        # 4) 温暖陪伴 warm_cozy：1.15 舒缓拆泡、2-5 句
        warm_snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("warm_cozy", delta=0.55),),
            now_ts=t0,
        )
        b_warm = render_affect_expression(warm_snap, tone_cue_level="P7")
        self.assertEqual(b_warm.bubble_delay_scale, BUBBLE_DELAY_SCALE_CALM)
        self.assertFalse(b_warm.affect_disables_split)
        self.assertIn("2–5 句", b_warm.length_guidance)
        self.assertIsNone(_FORBIDDEN_PROMPT_RE.search(b_warm.affect_cue))

        # 5) 中度 angry(owner)：唯一触发 affect_disables_split=True、1-2 句、压低开心/夸夸桶、禁止积极复合
        angry_snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("angry", delta=0.55, target_scope="owner"),),
            now_ts=t0,
        )
        angry_snap = apply_affect_stimuli(
            angry_snap,
            (AffectStimulus("angry", delta=0.55, target_scope="owner"),),
            now_ts=t0 + 30,
        )
        b_angry = render_affect_expression(angry_snap, tone_cue_level="P7")
        self.assertTrue(b_angry.affect_disables_split)
        self.assertEqual(b_angry.bubble_delay_scale, BUBBLE_DELAY_SCALE_DEFAULT)
        self.assertIn("1–2 句", b_angry.length_guidance)
        self.assertIsNone(_FORBIDDEN_PROMPT_RE.search(b_angry.affect_cue))
        bias_map = dict(b_angry.sticker_bucket_bias)
        self.assertLess(bias_map["开心"], 0.5)
        self.assertGreater(bias_map["炸毛"], 1.0)

        # 主人长段倾诉 (>= 80 字) 自适应放开篇幅
        b_angry_long = render_affect_expression(
            angry_snap, tone_cue_level="P7", owner_message_chars=120
        )
        self.assertGreater(b_angry_long.max_output_tokens, b_angry.max_output_tokens)

        # 6) Top-2 双味道复合渲染（非中度生气）<= 70 字且无禁词
        composite_snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (
                AffectStimulus("hurt_chain", delta=0.55),
                AffectStimulus("joy_smug", delta=0.50),
            ),
            now_ts=t0,
        )
        b_comp = render_affect_expression(composite_snap, tone_cue_level="P7")
        self.assertTrue(1 <= len(b_comp.affect_cue) <= MAX_AFFECT_CUE_CHARS)
        self.assertIsNone(_FORBIDDEN_PROMPT_RE.search(b_comp.affect_cue))
        self.assertIn("aff_comp_", b_comp.cue_id)
        self.assertFalse(b_comp.affect_disables_split)

        # 7) 恶意 cue_overrides 含数字/枚举/术语时被过滤回落内置安全池
        b_safe = render_affect_expression(
            warm_snap,
            tone_cue_level="P7",
            cue_overrides={"warm_cozy:active": ("warm_cozy intensity 0.9 焦虑症",)},
        )
        self.assertIsNone(_FORBIDDEN_PROMPT_RE.search(b_safe.affect_cue))

    def test_serialization_deserialization_bounds_and_readonly_summary(self) -> None:
        t0 = 1_700_120_000
        snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (
                AffectStimulus("worried", delta=0.80, branch_hint="heavy"),
                AffectStimulus("warm_cozy", delta=0.45),
            ),
            now_ts=t0,
            owner_message_text="晚安先睡了",
            is_owner_turn=True,
        )
        encoded = serialize_flavor_snapshot(snap)
        self.assertLessEqual(len(encoded.encode("utf-8")), MAX_AFFECT_JSON_BYTES)
        self.assertNotIn("offline_gap_detected", encoded)

        decoded, is_corrupt = parse_flavor_snapshot_strict(encoded)
        self.assertFalse(is_corrupt)
        self.assertEqual(len(decoded.active), len(snap.active))
        self.assertEqual(decoded.active[0].flavor_id, snap.active[0].flavor_id)
        self.assertEqual(decoded.last_turn_closed_cleanly, True)
        self.assertEqual(decoded.last_closed_at, t0)
        self.assertEqual(decoded.silence_anchor_ts, t0)

        # 损坏输入安全降级为空快照
        for bad in (
            "{bad-json",
            "[]",
            json.dumps({"v": 999, "active": []}),
            json.dumps({"v": 1, "active": [{"id": "unknown", "i": 0.5}]}),
            "x" * (MAX_AFFECT_JSON_BYTES + 10),
        ):
            parsed, corrupt = parse_flavor_snapshot_strict(bad)
            self.assertTrue(corrupt)
            self.assertEqual(deserialize_flavor_snapshot(bad).active, ())
            self.assertEqual(parsed.active, ())

        # 只读摘要校验（不含 raw intensity，含 is_moderate_negative 与只读映射）
        summary = build_affect_readonly_summary(
            snap,
            now_ts=t0 + 60,
            enabled=True,
            offline_gap_detected=False,
        )
        self.assertIsInstance(summary, AffectReadonlySummary)
        self.assertTrue(summary.enabled)
        self.assertTrue(summary.has_active)
        self.assertEqual(summary.dominant_polarity, "mixed")
        self.assertTrue(summary.is_moderate_negative)  # worried heavy >= 0.65
        self.assertTrue(summary.last_turn_closed_cleanly)
        self.assertFalse(summary.offline_gap_detected)
        for item in summary.active_items:
            self.assertNotIn("intensity", item)
            with self.assertRaises(TypeError):
                item["stage"] = "mutated"  # type: ignore[index]

        # enabled=False 时不输出活跃列表但保留 offline_gap_detected 透传
        disabled_summary = build_affect_readonly_summary(
            snap,
            now_ts=t0 + 60,
            enabled=False,
            offline_gap_detected=True,
        )
        self.assertFalse(disabled_summary.enabled)
        self.assertFalse(disabled_summary.has_active)
        self.assertEqual(disabled_summary.dominant_polarity, "neutral")
        self.assertTrue(disabled_summary.offline_gap_detected)

    def test_early_resolution_shifts_chain_schedule_without_stage_regression(self) -> None:
        t0 = 1_700_130_000
        # 1) angry(owner) moderate -> 真诚道歉提前进入 cooling -> 后续 advance_flavors 严禁回退 moderate
        snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("angry", delta=0.55, target_scope="owner"),),
            now_ts=t0,
        )
        snap = apply_affect_stimuli(
            snap,
            (AffectStimulus("angry", delta=0.55, target_scope="owner"),),
            now_ts=t0 + 30,
        )
        self.assertEqual(snap.active[0].stage, "moderate")

        t_apology = t0 + 300
        apologized = apply_affect_stimuli(
            snap,
            (AffectStimulus("warm_cozy", delta=0.30, is_soothing=True, is_sincere_apology=True),),
            now_ts=t_apology,
        )
        angry_after = [f for f in apologized.active if f.flavor_id == "angry"]
        self.assertEqual(len(angry_after), 1)
        self.assertEqual(angry_after[0].stage, "cooling")

        # 推进 60s 后仍保持 cooling（绝不回退到 moderate），推进 90m 后单调到期归零
        after_60s = advance_flavors(apologized, t_apology + 60)
        angry_60s = [f for f in after_60s.active if f.flavor_id == "angry"]
        self.assertEqual(len(angry_60s), 1)
        self.assertEqual(angry_60s[0].stage, "cooling")

        after_90m = advance_flavors(apologized, t_apology + 90 * 60)
        self.assertFalse(any(f.flavor_id == "angry" for f in after_90m.active))

        # 2) hurt_chain hurt -> 低置信度顺毛严禁改动或消解阶段链
        hurt_snap = apply_affect_stimuli(
            FlavorStateSnapshot(),
            (AffectStimulus("hurt_chain", delta=0.80, target_scope="owner"),),
            now_ts=t0,
        )
        self.assertEqual(hurt_snap.active[0].stage, "hurt")

        hurt_low_conf = apply_affect_stimuli(
            hurt_snap,
            (
                AffectStimulus(
                    "warm_cozy",
                    delta=0.35,
                    confidence=0.40,
                    is_soothing=True,
                    is_sincere_apology=True,
                ),
            ),
            now_ts=t0 + 300,
        )
        hurt_still = [f for f in hurt_low_conf.active if f.flavor_id == "hurt_chain"]
        self.assertEqual(len(hurt_still), 1)
        self.assertEqual(hurt_still[0].stage, "hurt")

        # 3) hurt_chain hurt -> 高置信度顺毛/投喂提前进入 softened -> 后续 advance_flavors 严禁回退 hurt

        t_sooth = t0 + 600
        softened = apply_affect_stimuli(
            hurt_snap,
            (AffectStimulus("joy_smug", delta=0.25, source="feed", is_soothing=True),),
            now_ts=t_sooth,
        )
        hurt_soft = [f for f in softened.active if f.flavor_id == "hurt_chain"]
        self.assertEqual(len(hurt_soft), 1)
        self.assertEqual(hurt_soft[0].stage, "softened")

        # 推进 60s 仍保持 softened，推进 6h 单调进入 longing，推进 14h 单调到期归零
        hurt_60s = advance_flavors(softened, t_sooth + 60)
        self.assertEqual(
            [f for f in hurt_60s.active if f.flavor_id == "hurt_chain"][0].stage,
            "softened",
        )
        hurt_6h = advance_flavors(softened, t_sooth + 6 * 3600)
        self.assertEqual(
            [f for f in hurt_6h.active if f.flavor_id == "hurt_chain"][0].stage,
            "longing",
        )
        hurt_14h = advance_flavors(softened, t_sooth + 14 * 3600)
        self.assertFalse(any(f.flavor_id == "hurt_chain" for f in hurt_14h.active))

    def test_moderate_angry_owner_suppresses_positive_bonus_from_worried_resolution(
        self,
    ) -> None:
        from core.persona.affect_flavors import _apply_resolution_signals

        t0 = 1_700_140_000
        angry_mod = ActiveFlavor(
            flavor_id="angry",
            kind=FlavorKind.CHAIN,
            polarity=FlavorPolarity.NEGATIVE,
            stage="moderate",
            target_scope="owner",
            started_at=t0,
            updated_at=t0,
            expires_at=t0 + 3 * 3600,
            tau_seconds=7200.0,
            intensity=0.75,
        )
        worried_mild = ActiveFlavor(
            flavor_id="worried",
            kind=FlavorKind.TIDAL,
            polarity=FlavorPolarity.NEGATIVE,
            stage="mild",
            target_scope="owner",
            started_at=t0,
            updated_at=t0,
            expires_at=t0 + 45 * 60,
            tau_seconds=1420.0,
            intensity=0.50,
        )
        reassurance = AffectStimulus(
            "warm_cozy",
            delta=0.35,
            is_soothing=True,
            is_sincere_apology=False,
            branch_hint="reassurance",
        )

        # 直接校验 _apply_resolution_signals：worried 被消解、已有/新增正向味道均被中度生气清空
        pre_positive = ActiveFlavor(
            flavor_id="joy_smug",
            kind=FlavorKind.TIDAL,
            polarity=FlavorPolarity.POSITIVE,
            stage="active",
            target_scope="owner",
            started_at=t0,
            updated_at=t0,
            expires_at=t0 + 30 * 60,
            tau_seconds=950.0,
            intensity=0.45,
        )
        resolved = _apply_resolution_signals(
            [angry_mod, worried_mild, pre_positive],
            reassurance,
            now_ts=t0 + 60,
            low_confidence=False,
        )
        self.assertEqual([f.flavor_id for f in resolved], ["angry"])
        self.assertFalse(any(f.polarity is FlavorPolarity.POSITIVE for f in resolved))

        # 端到端 apply_affect_stimuli 多刺激同批处理同样零正向泄露
        snap = FlavorStateSnapshot(active=(angry_mod, worried_mild), silence_anchor_ts=t0)
        after = apply_affect_stimuli(
            snap,
            (reassurance, AffectStimulus("joy_smug", delta=0.50)),
            now_ts=t0 + 60,
        )
        self.assertEqual([f.flavor_id for f in after.active], ["angry"])
        self.assertEqual(after.active[0].stage, "moderate")
        self.assertFalse(any(f.polarity is FlavorPolarity.POSITIVE for f in after.active))


if __name__ == "__main__":
    unittest.main()
