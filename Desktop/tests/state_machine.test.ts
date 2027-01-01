import { describe, expect, it } from "vitest";
import { createOfflineMockSnapshot } from "../src/bridge/tauri_ipc";
import {
  PetActionStateMachine,
  pickGentleStrokeClip,
  resolveClipForState,
} from "../src/renderer/state_machine";
import {
  CORE_24_CLIPS,
  DESKTOP_VALID_AFFECT_FLAVORS,
  createFallbackStaticManifest,
  type AffectFlavorId,
  type AssetPackManifest,
} from "../src/types";

function makeTestManifest(options: { withExtended?: boolean } = {}): AssetPackManifest {
  const base = createFallbackStaticManifest("sprites/idle.png");
  const clips: AssetPackManifest["clips"] = {};
  for (const clipId of CORE_24_CLIPS) {
    clips[clipId] = {
      ...base.clips[clipId],
      files: [`clips/${clipId}/sheet_000.webp`],
      fps: 10,
      spritesheet: {
        cols: 4,
        rows: 2,
        frameCount: 6,
        frameW: 600,
        frameH: 400,
      },
    };
  }
  if (options.withExtended) {
    clips.eat_hotpot = {
      files: ["clips/eat_hotpot/sheet_000.webp"],
      fps: 10,
      renderScale: 1,
      renderOffsetY: 0,
      loop: false,
      tier: "extended",
      spritesheet: { cols: 4, rows: 2, frameCount: 6, frameW: 600, frameH: 400 },
    };
    clips.act_doze_wake = {
      files: ["clips/act_doze_wake/sheet_000.webp"],
      fps: 10,
      renderScale: 1,
      renderOffsetY: 0,
      loop: false,
      tier: "extended",
      spritesheet: { cols: 4, rows: 2, frameCount: 4, frameW: 600, frameH: 400 },
    };
    clips.act_nap.segments = {
      start: { clip: "act_yawn" },
      loop: { clip: "act_nap" },
      end: { clip: "act_doze_wake" },
    };
    base.stateMapping.feed.keywords["火锅"] = "eat_hotpot";
  }

  return {
    ...base,
    assetKind: "spritesheet",
    clips,
  };
}

describe("resolveClipForState (Core 24 + Extended slot)", () => {
  it("maps all 4 activity modes accurately", () => {
    const manifest = makeTestManifest();
    const cases: Array<["活跃" | "摸鱼" | "犯困" | "休眠", string]> = [
      ["活跃", "idle"],
      ["摸鱼", "whisper_daydream"],
      ["犯困", "act_yawn"],
      ["休眠", "act_nap"],
    ];

    for (const [mode, expectedClip] of cases) {
      const snap = createOfflineMockSnapshot({
        activity_mode: mode,
        micro_state: {
          pose_hint: expectedClip,
          mood_flavor: "neutral",
          energy_band: mode === "休眠" ? "sleeping" : "normal",
          is_sleeping: mode === "休眠",
          is_awake_recently: false,
          pending_approval_count: 0,
          background_glint: "none",
        },
      });
      const resolved = resolveClipForState(manifest, snap);
      expect(resolved.clipId).toBe(expectedClip);
    }
  });

  it("enforces P1 sleep override over affect, glint, touch, and feed with zero sound", () => {
    const manifest = makeTestManifest();
    const sleepingSnap = createOfflineMockSnapshot({
      activity_mode: "休眠",
      background_glint: "thinking",
      affect: {
        enabled: true,
        has_active: true,
        dominant_polarity: "negative",
        is_moderate_negative: true,
        active_items: [
          {
            flavor_id: "angry",
            label_zh: "生气",
            polarity: "negative",
            target_scope: "owner",
            stage: "peak",
            remaining_seconds: 900,
          },
        ],
        last_turn_closed_cleanly: false,
        offline_gap_detected: false,
      },
      micro_state: {
        pose_hint: "act_nap",
        mood_flavor: "angry",
        energy_band: "sleeping",
        is_sleeping: true,
        is_awake_recently: false,
        pending_approval_count: 2,
        background_glint: "none",
      },
    });

    const fromState = resolveClipForState(manifest, sleepingSnap);
    expect(fromState.clipId).toBe("act_nap");
    expect(fromState.sound).toBeNull();
    expect(fromState.reason).toBe("sleep_override");

    const fromTouch = resolveClipForState(manifest, sleepingSnap, {
      touchZone: "head",
      touchGesture: "tap",
    });
    expect(fromTouch.clipId).toBe("act_nap");
    expect(fromTouch.sound).toBeNull();

    const fromFeed = resolveClipForState(manifest, sleepingSnap, {
      foodName: "牛肉火锅",
    });
    expect(fromFeed.clipId).toBe("act_nap");
    expect(fromFeed.sound).toBeNull();
  });

  it("maps all 8 affect flavors and maps angry cooling -> click_shy", () => {
    const manifest = makeTestManifest();
    const expectedMap: Record<AffectFlavorId, string> = {
      joy_smug: "click_happy",
      warm_cozy: "play_pet_cat",
      flustered: "click_shy",
      excited: "act_spin",
      hurt_chain: "bal_frown",
      angry: "play_gamer_rage",
      worried: "work_wait",
      down_guilty: "bal_zero",
    };

    for (const flavor of DESKTOP_VALID_AFFECT_FLAVORS) {
      const snap = createOfflineMockSnapshot({
        affect: {
          enabled: true,
          has_active: true,
          dominant_polarity: "positive",
          is_moderate_negative: false,
          active_items: [
            {
              flavor_id: flavor,
              label_zh: flavor,
              polarity: "positive",
              target_scope: "owner",
              stage: "peak",
              remaining_seconds: 1200,
            },
          ],
          last_turn_closed_cleanly: false,
          offline_gap_detected: false,
        },
      });
      const res = resolveClipForState(manifest, snap);
      expect(res.clipId).toBe(expectedMap[flavor]);
    }

    const angryCoolingSnap = createOfflineMockSnapshot({
      affect: {
        enabled: true,
        has_active: true,
        dominant_polarity: "negative",
        is_moderate_negative: false,
        active_items: [
          {
            flavor_id: "angry",
            label_zh: "余怒未消",
            polarity: "negative",
            target_scope: "owner",
            stage: "cooling",
            remaining_seconds: 400,
          },
        ],
        last_turn_closed_cleanly: false,
        offline_gap_detected: false,
      },
    });
    const coolingRes = resolveClipForState(manifest, angryCoolingSnap);
    expect(coolingRes.clipId).toBe("click_shy");
    expect(coolingRes.sound).toBeNull();
  });

  it("resolves food keywords with Extended 106 slot and Core 24 fallback", () => {
    const coreManifest = makeTestManifest({ withExtended: false });
    const extManifest = makeTestManifest({ withExtended: true });
    const snap = createOfflineMockSnapshot();

    const coreFeed = resolveClipForState(coreManifest, snap, {
      foodName: "牛肉火锅",
      foodActionHint: "eat_hotpot",
    });
    expect(coreFeed.clipId).toBe("eat_snack");
    expect(coreFeed.sound).toBe("nom");

    const extFeed = resolveClipForState(extManifest, snap, {
      foodName: "牛肉火锅",
      foodActionHint: "eat_hotpot",
    });
    expect(extFeed.clipId).toBe("eat_hotpot");
    expect(extFeed.sound).toBe("nom");
  });

  it("maps touch zones, all 5 background glints, and edge_peek", () => {
    const manifest = makeTestManifest();
    const snap = createOfflineMockSnapshot();

    expect(
      resolveClipForState(manifest, snap, {
        touchZone: "head",
        touchGesture: "tap",
      }),
    ).toMatchObject({ clipId: "click_wave", sound: "palm" });
    expect(
      resolveClipForState(manifest, snap, {
        touchZone: "cheek",
        touchGesture: "tap",
      }),
    ).toMatchObject({ clipId: "click_shy", sound: "nya" });
    expect(
      resolveClipForState(manifest, snap, {
        touchZone: "body",
        touchGesture: "tap",
      }),
    ).toMatchObject({ clipId: "click_shy", sound: "bonk" });
    expect(
      resolveClipForState(manifest, snap, {
        touchZone: "head",
        touchGesture: "stroke",
      }).clipId,
    ).not.toBe("click_tickle");

    // Gentle stroke pool rotates without immediate repeats and degrades cleanly on Core-24
    const strokeA = pickGentleStrokeClip(manifest, "", () => 0);
    const strokeB = pickGentleStrokeClip(manifest, strokeA, () => 0);
    expect(["click_shy", "click_happy"]).toContain(strokeA);
    expect(["click_shy", "click_happy"]).toContain(strokeB);
    expect(strokeB).not.toBe(strokeA);

    const fullManifest = makeTestManifest();
    fullManifest.clips.act_hum = { ...fullManifest.clips.idle };
    fullManifest.clips.act_tail_pat = { ...fullManifest.clips.idle };
    const seen = new Set<string>();
    for (const r of [0, 0.3, 0.6, 0.9]) {
      seen.add(pickGentleStrokeClip(fullManifest, "", () => r));
    }
    expect(seen).toEqual(new Set(["click_shy", "act_hum", "act_tail_pat", "click_happy"]));
    expect(
      resolveClipForState(manifest, snap, { dragging: true }).clipId,
    ).toBe("drag");

    const glints: Array<
      ["thinking" | "tool" | "note" | "coding" | "result", string]
    > = [
      ["thinking", "work_think"],
      ["tool", "work_tool"],
      ["note", "act_note"],
      ["coding", "act_code"],
      ["result", "work_result"],
    ];
    for (const [glint, expected] of glints) {
      const gSnap = createOfflineMockSnapshot({ background_glint: glint });
      expect(resolveClipForState(manifest, gSnap).clipId).toBe(expected);
    }

    expect(
      resolveClipForState(manifest, snap, { docked: true }).clipId,
    ).toBe("whisper_screen");
    expect(
      resolveClipForState(manifest, snap, { docked: true, edgeWave: true })
        .clipId,
    ).toBe("click_wave");
  });
});

describe("PetActionStateMachine (Start -> Loop -> End)", () => {
  it("runs sub-clip Start -> Loop -> End -> next clip sequence cleanly", () => {
    const manifest = makeTestManifest({ withExtended: true });
    const machine = new PetActionStateMachine(manifest, "idle");

    // Transition into act_nap (start=act_yawn[6f], loop=act_nap[6f], end=act_doze_wake[4f] @ 10fps)
    const enter = machine.transitionTo("act_nap", { immediate: true });
    expect(enter.stage).toBe("start");
    expect(enter.activeClipId).toBe("act_yawn");

    // Advance 0.6s (6 frames @ 10fps) -> enters loop stage
    const toLoop = machine.step(0.6);
    expect(toLoop.stage).toBe("loop");
    expect(toLoop.activeClipId).toBe("act_nap");
    expect(toLoop.stageChanged).toBe(true);

    // Loop wraps around without leaving loop stage
    const midLoop = machine.step(0.9);
    expect(midLoop.stage).toBe("loop");
    expect(midLoop.activeClipId).toBe("act_nap");

    // Request transition back to idle -> plays end segment first (act_doze_wake)
    const beginEnd = machine.transitionTo("idle");
    expect(beginEnd.stage).toBe("end");
    expect(beginEnd.activeClipId).toBe("act_doze_wake");

    // Advance 0.4s (4 frames @ 10fps) -> completes end segment and switches to idle
    const afterEnd = machine.step(0.4);
    expect(afterEnd.rootClipId).toBe("idle");
    expect(afterEnd.activeClipId).toBe("idle");
    expect(afterEnd.stage).toBe("loop");
  });

  it("supports frame-range Start -> Loop -> End segments and one-shot return", () => {
    const manifest = makeTestManifest();
    manifest.clips.click_happy.segments = {
      start: { startFrame: 0, endFrame: 1 }, // 2 frames
      loop: { startFrame: 2, endFrame: 3 }, // 2 frames
      end: { startFrame: 4, endFrame: 5 }, // 2 frames
    };

    const machine = new PetActionStateMachine(manifest, "idle");
    const enter = machine.transitionTo("click_happy", {
      immediate: true,
      oneShot: true,
      returnClipId: "idle",
    });
    expect(enter.stage).toBe("start");
    expect(enter.frameIndex).toBe(0);

    // 2 frames @ 10fps = 0.2s -> loop stage at frame 2
    const atLoop = machine.step(0.2);
    expect(atLoop.stage).toBe("loop");
    expect(atLoop.frameIndex).toBe(2);

    // 2 frames -> end stage at frame 4 (since oneShot is non-looping)
    const atEnd = machine.step(0.2);
    expect(atEnd.stage).toBe("end");
    expect(atEnd.frameIndex).toBe(4);

    // 2 frames -> returns automatically to base clip `idle`
    const done = machine.step(0.2);
    expect(done.completedOneShot).toBe(true);
    expect(done.activeClipId).toBe("idle");
    expect(done.stage).toBe("loop");
  });
});
