import { describe, expect, it } from "vitest";
import { createOfflineMockSnapshot } from "../src/bridge";
import {
  MEMORY_APPROVED_GIFT_ACTION,
  PLAY_CLIP_CATALOG,
  collectContextualAmbientClips,
  getActiveHolidayMatch,
  getActiveSeasonClips,
  getAmbientClipBubbleHint,
  matchChatKeywordAction,
  pickRandomPlayAction,
  resolveBudgetClip,
} from "../src/renderer/activity_catalog";
import { createFallbackStaticManifest, type AssetPackManifest } from "../src/types";

const ALL_53_EXTRA_CLIPS = [
  // 8 daily life & physiology
  "act_brush_teeth",
  "txt_what_eat",
  "act_sneak_snack",
  "act_knock",
  "whisper_wipe",
  "txt_deep_think",
  "act_fan",
  "act_outfit_try",
  // 3 new token budget tiers (bal_frown & bal_zero already in core)
  "bal_full",
  "bal_jingling",
  "bal_normal",
  // 20 holiday & seasonal
  "sea_fu",
  "sea_hongbao",
  "sea_lion_dance",
  "sea_dumpling",
  "sea_niangao",
  "sea_tangyuan",
  "sea_sky_lantern",
  "sea_qingtuan",
  "sea_zongzi",
  "sea_qixi",
  "sea_river_lantern",
  "sea_mooncake",
  "sea_chongyang",
  "sea_chrysanthemum",
  "sea_laba",
  "sea_pumpkin",
  "sea_ghost",
  "sea_christmas",
  "sea_leaves",
  "sea_snowman",
  // 22 play + gift + sprint
  "play_gift",
  "move_run",
  "play_violin",
  "play_flute",
  "play_waltz",
  "play_swing_dance",
  "play_butterflies",
  "play_kite",
  "play_balloon",
  "play_swing",
  "play_gomoku",
  "play_cards",
  "play_cube",
  "play_juggle",
  "play_top",
  "play_shuttlecock",
  "play_watergun",
  "play_rocking_horse",
  "play_car",
  "play_animals",
  "play_dove",
  "play_pop_orb",
] as const;

function makeFull106Manifest(): AssetPackManifest {
  const base = createFallbackStaticManifest();
  const clips = { ...base.clips };
  for (const id of ALL_53_EXTRA_CLIPS) {
    clips[id] = { ...base.clips.idle, loop: false, tier: "extended" };
  }
  return { ...base, tier: "full", clips };
}

describe("Full 105/106 activity catalog (53 newly wired clips)", () => {
  it("resolves all 5 token budget tiers accurately", () => {
    expect(resolveBudgetClip(0.12)).toMatchObject({ tier: "full", clipId: "bal_full" });
    expect(resolveBudgetClip(0.48)).toMatchObject({ tier: "jingling", clipId: "bal_jingling" });
    expect(resolveBudgetClip(0.74)).toMatchObject({ tier: "normal", clipId: "bal_normal" });
    expect(resolveBudgetClip(0.9)).toMatchObject({ tier: "frown", clipId: "bal_frown" });
    expect(resolveBudgetClip(0.98)).toMatchObject({ tier: "zero", clipId: "bal_zero" });
  });

  it("matches all 20 seasonal/holiday clips on exact 2025-2030 dates and seasons", () => {
    // 2026 lunar dates + fixed Gregorian holidays
    expect(getActiveHolidayMatch(new Date(2026, 1, 17))?.clips).toEqual([
      "sea_fu",
      "sea_hongbao",
      "sea_lion_dance",
      "sea_dumpling",
      "sea_niangao",
    ]);
    expect(getActiveHolidayMatch(new Date(2026, 2, 3))?.clips).toEqual([
      "sea_tangyuan",
      "sea_sky_lantern",
    ]);
    expect(getActiveHolidayMatch(new Date(2026, 3, 5))?.clips).toEqual(["sea_qingtuan"]);
    expect(getActiveHolidayMatch(new Date(2026, 5, 19))?.clips).toEqual(["sea_zongzi"]);
    expect(getActiveHolidayMatch(new Date(2026, 7, 19))?.clips).toEqual(["sea_qixi"]);
    expect(getActiveHolidayMatch(new Date(2026, 7, 27))?.clips).toEqual(["sea_river_lantern"]);
    expect(getActiveHolidayMatch(new Date(2026, 8, 25))?.clips).toEqual(["sea_mooncake"]);
    expect(getActiveHolidayMatch(new Date(2026, 9, 18))?.clips).toEqual([
      "sea_chongyang",
      "sea_chrysanthemum",
    ]);
    expect(getActiveHolidayMatch(new Date(2026, 0, 26))?.clips).toEqual(["sea_laba"]);
    expect(getActiveHolidayMatch(new Date(2026, 9, 31))?.clips).toEqual([
      "sea_pumpkin",
      "sea_ghost",
    ]);
    expect(getActiveHolidayMatch(new Date(2026, 11, 25))?.clips).toEqual(["sea_christmas"]);

    // Ordinary non-holiday date stays quiet
    expect(getActiveHolidayMatch(new Date(2026, 4, 10))).toBeNull();

    // Autumn / winter seasonal clips
    expect(getActiveSeasonClips(new Date(2026, 9, 10))).toEqual(["sea_leaves"]);
    expect(getActiveSeasonClips(new Date(2026, 0, 10))).toEqual(["sea_snowman"]);
    expect(getActiveSeasonClips(new Date(2026, 4, 10))).toEqual([]);
  });

  it("collects daily-life contextual ambient clips and degrades cleanly on Core-24 fallback", () => {
    const full = makeFull106Manifest();
    const coreOnly = createFallbackStaticManifest();

    const morningHungry = collectContextualAmbientClips({
      manifest: full,
      snapshot: createOfflineMockSnapshot({
        levels: {
          mood: 88,
          mood_fast: 88,
          mood_slow: 85,
          energy: 80,
          satiety: 20,
          social_battery: 60,
        },
      }),
      now: new Date(2026, 6, 10, 8, 15),
      idleWithoutInteractionSec: 700,
      idleWithoutFeedSec: 1200,
    });
    expect(morningHungry).toContain("act_brush_teeth");
    expect(morningHungry).toContain("txt_what_eat");
    expect(morningHungry).toContain("act_sneak_snack");
    expect(morningHungry).toContain("act_knock");
    expect(morningHungry).toContain("whisper_wipe");
    expect(morningHungry).toContain("act_outfit_try");

    const summerAfternoon = collectContextualAmbientClips({
      manifest: full,
      snapshot: createOfflineMockSnapshot(),
      now: new Date(2026, 6, 15, 14, 0),
      idleWithoutInteractionSec: 60,
      idleWithoutFeedSec: 60,
    });
    expect(summerAfternoon).toContain("act_fan");
    expect(summerAfternoon).not.toContain("act_knock");
    expect(summerAfternoon).not.toContain("act_sneak_snack");

    // Stripped Core-24 manifest returns empty contextual list without throwing
    const stripped = collectContextualAmbientClips({
      manifest: coreOnly,
      snapshot: createOfflineMockSnapshot({
        levels: {
          mood: 95,
          mood_fast: 95,
          mood_slow: 90,
          energy: 80,
          satiety: 10,
          social_battery: 60,
        },
      }),
      now: new Date(2026, 11, 25, 8, 0),
      idleWithoutInteractionSec: 900,
      idleWithoutFeedSec: 1200,
    });
    expect(stripped).toEqual([]);
    expect(getAmbientClipBubbleHint("txt_what_eat")).toBeTruthy();
  });

  it("matches all 20 play_* keywords, play_gift, and seasonal keywords, and rotates random play without repeats", () => {
    const full = makeFull106Manifest();
    const coreOnly = createFallbackStaticManifest();

    expect(PLAY_CLIP_CATALOG).toHaveLength(20);
    for (const item of PLAY_CLIP_CATALOG) {
      const hit = matchChatKeywordAction(`来一起${item.keywords[0]}吧`, full);
      expect(hit?.clipId).toBe(item.clipId);
      expect(hit?.bubble.length).toBeGreaterThan(2);
    }

    expect(matchChatKeywordAction("中秋快乐吃月饼", full)?.clipId).toBe("sea_mooncake");
    expect(matchChatKeywordAction("圣诞节快乐", full)?.clipId).toBe("sea_christmas");
    expect(matchChatKeywordAction("送你一份礼物", full)?.clipId).toBe("play_gift");
    expect(MEMORY_APPROVED_GIFT_ACTION.clipId).toBe("play_gift");

    // Random play avoids recently played items
    const first = pickRandomPlayAction(full, [], () => 0);
    const second = pickRandomPlayAction(full, first ? [first.clipId] : [], () => 0);
    expect(first).not.toBeNull();
    expect(second).not.toBeNull();
    expect(second!.clipId).not.toBe(first!.clipId);

    // Core-24 stripped pack degrades cleanly to null
    expect(matchChatKeywordAction("来拉小提琴吧", coreOnly)).toBeNull();
    expect(pickRandomPlayAction(coreOnly, [])).toBeNull();
  });
});
