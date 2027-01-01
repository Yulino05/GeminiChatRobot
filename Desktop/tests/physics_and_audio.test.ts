import { describe, expect, it, vi } from "vitest";
import { PetAudioPlayer, type AudioElementLike } from "../src/renderer/audio";
import { PetFxLayer } from "../src/renderer/fx_layer";
import {
  BreathingBlinkController,
  SpringDamper2D,
  classifyHitZone,
} from "../src/renderer/physics";
import { PetGestureDetector } from "../src/windows/pet/pet_controller";
import {
  CANONICAL_SOUND_KEYS,
  createFallbackStaticManifest,
} from "../src/types";

describe("SpringDamper2D, BreathingBlinkController, and classifyHitZone", () => {
  it("oscillates on impulse (Q-bounce) and settles smoothly without NaN on large dt", () => {
    const spring = new SpringDamper2D();
    spring.impulse(0, 260, 2.0);

    let maxPosY = 0;
    let sawNegativeOvershoot = false;
    for (let i = 0; i < 120; i += 1) {
      const s = spring.update(1 / 60);
      expect(Number.isFinite(s.offsetY)).toBe(true);
      expect(Number.isFinite(s.scaleX)).toBe(true);
      expect(Number.isFinite(s.scaleY)).toBe(true);
      if (s.offsetY > maxPosY) {
        maxPosY = s.offsetY;
      }
      if (s.offsetY < -0.5) {
        sawNegativeOvershoot = true;
      }
    }

    expect(maxPosY).toBeGreaterThan(5);
    expect(sawNegativeOvershoot).toBe(true);

    // Clamps extreme dt safely
    const afterSpike = spring.update(999);
    expect(Number.isFinite(afterSpike.offsetX)).toBe(true);
    expect(Number.isFinite(afterSpike.offsetY)).toBe(true);

    for (let i = 0; i < 300; i += 1) {
      spring.update(1 / 60);
    }
    expect(spring.isSettled()).toBe(true);

    // Tilt pendulum channel oscillates within +-22deg and settles back to 0
    spring.setTiltTarget(18);
    let maxTilt = 0;
    for (let i = 0; i < 60; i += 1) {
      const s = spring.update(1 / 60);
      expect(Math.abs(s.tiltDeg)).toBeLessThanOrEqual(22);
      if (s.tiltDeg > maxTilt) {
        maxTilt = s.tiltDeg;
      }
    }
    expect(maxTilt).toBeGreaterThan(10);
    spring.setTiltTarget(0);
    for (let i = 0; i < 240; i += 1) {
      spring.update(1 / 60);
    }
    expect(spring.isSettled()).toBe(true);
  });

  it("manages FX particles, landing shockwaves, and sleeping Zzz lifecycle safely", () => {
    const fx = new PetFxLayer();
    expect(fx.hasActiveEffects()).toBe(false);

    fx.spawnStrokeBurst(170, 140);
    fx.spawnTapBurst(170, 180, true);
    fx.spawnFeedBurst(170, 180);
    fx.spawnLandingImpact(170, 340);
    expect(fx.hasActiveEffects()).toBe(true);

    // Advance past all lifetimes -> clears cleanly
    for (let i = 0; i < 90; i += 1) {
      fx.update(0.04);
    }
    expect(fx.hasActiveEffects()).toBe(false);

    // Sleeping spawns periodic Zzz particles
    for (let i = 0; i < 40; i += 1) {
      fx.update(0.04, { isSleeping: true, sleepOriginX: 190, sleepOriginY: 160 });
    }
    expect(fx.hasActiveEffects()).toBe(true);
    fx.clear();
    expect(fx.hasActiveEffects()).toBe(false);
  });

  it("produces gentle breathing and periodic blink pulse when awake, zero blink when sleeping", () => {
    const ctrl = new BreathingBlinkController(() => 1.0);
    let sawBlink = false;
    for (let i = 0; i < 80; i += 1) {
      const sample = ctrl.update(0.02, { isSleeping: false, energyBand: "normal" });
      expect(sample.breathScaleY).toBeGreaterThan(0.97);
      expect(sample.breathScaleY).toBeLessThan(1.03);
      if (sample.blinkWeight > 0.2) {
        sawBlink = true;
      }
    }
    expect(sawBlink).toBe(true);

    const sleepSample = ctrl.update(0.05, { isSleeping: true });
    expect(sleepSample.blinkWeight).toBe(0);
  });

  it("classifies normalized sprite hit coordinates into head, cheek, and body", () => {
    expect(classifyHitZone(0.5, 0.18)).toBe("head");
    expect(classifyHitZone(0.32, 0.44)).toBe("cheek");
    expect(classifyHitZone(0.5, 0.72)).toBe("body");
    expect(classifyHitZone(0.05, 0.45)).toBe("body");
  });
});

describe("PetAudioPlayer", () => {
  it("plays all 7 canonical WAV sounds when ungated and blocks when gated", () => {
    let now = 1000;
    const playedUrls: string[] = [];
    const playSpy = vi.fn();

    const player = new PetAudioPlayer({
      nowProvider: () => now,
      minRepeatIntervalMs: 100,
      audioFactory: (url): AudioElementLike => ({
        volume: 1,
        currentTime: 0,
        play() {
          playedUrls.push(url);
          playSpy();
        },
        pause() {},
      }),
    });

    const manifest = createFallbackStaticManifest();
    player.configureFromManifest(manifest, "./assets/packs/catgirl_default");

    for (const key of CANONICAL_SOUND_KEYS) {
      expect(player.play(key)).toBe(true);
    }
    expect(playedUrls).toHaveLength(7);
    expect(playedUrls).toContain("./assets/packs/catgirl_default/sounds/nom.wav");
    expect(playedUrls).toContain("./assets/packs/catgirl_default/sounds/land.wav");

    // Cooldown prevents immediate spam
    expect(player.play("nya")).toBe(false);
    now += 150;
    expect(player.play("nya")).toBe(true);

    // Gated by muted
    now += 200;
    player.setGateState({ muted: true });
    expect(player.play("nya")).toBe(false);

    // Gated by sleeping
    player.setGateState({ muted: false, isSleeping: true });
    expect(player.play("palm")).toBe(false);

    // Gated by fullscreenPaused
    player.setGateState({ isSleeping: false, fullscreenPaused: true });
    expect(player.play("bonk")).toBe(false);

    // Gated by dndEnabled
    player.setGateState({ fullscreenPaused: false, dndEnabled: true });
    expect(player.play("alert")).toBe(false);

    // Ungated again -> plays cleanly
    player.setGateState({ dndEnabled: false });
    now += 200;
    expect(player.play("alert")).toBe(true);
  });
});

describe("PetGestureDetector", () => {
  const bounds = { left: 20, top: 60, width: 200, height: 240 };

  it("detects tap, double_tap, 5px immediate drag, and unpressed hover stroke", () => {
    const detector = new PetGestureDetector();

    // Tap on head (y=80 -> normY ~ 0.08)
    detector.onPointerDown({ x: 120, y: 80, timeMs: 100 });
    expect(detector.onPointerUp({ x: 121, y: 81, timeMs: 150 }, bounds)).toEqual({
      kind: "tap",
      zone: "head",
    });

    // Second quick tap on head -> double_tap
    detector.onPointerDown({ x: 120, y: 80, timeMs: 280 });
    expect(detector.onPointerUp({ x: 120, y: 80, timeMs: 320 }, bounds)).toEqual({
      kind: "double_tap",
      zone: "head",
    });

    // Unpressed hover rubbing back-and-forth on cheek -> stroke (decoupled from left-drag)
    expect(detector.onHoverMove({ x: 110, y: 160, timeMs: 1000 }, bounds)).toBeNull();
    expect(detector.onHoverMove({ x: 132, y: 160, timeMs: 1020 }, bounds)).toBeNull();
    expect(detector.onHoverMove({ x: 104, y: 161, timeMs: 1040 }, bounds)).toBeNull();
    expect(detector.onHoverMove({ x: 130, y: 160, timeMs: 1060 }, bounds)).toEqual({
      kind: "stroke",
      zone: "cheek",
    });
    // Cooldown prevents immediate spam
    expect(detector.onHoverMove({ x: 100, y: 160, timeMs: 1100 }, bounds)).toBeNull();
    expect(detector.onHoverMove({ x: 135, y: 160, timeMs: 1120 }, bounds)).toBeNull();
    expect(detector.onHoverMove({ x: 100, y: 160, timeMs: 1140 }, bounds)).toBeNull();

    // Left-button drag >= 5px in vertical direction -> immediate drag
    detector.onPointerDown({ x: 120, y: 220, timeMs: 2000 });
    expect(detector.onPointerMove({ x: 121, y: 223, timeMs: 2010 }, bounds)).toBeNull();
    expect(detector.onPointerMove({ x: 120, y: 226, timeMs: 2020 }, bounds)).toEqual({
      kind: "drag",
      zone: "body",
    });
    expect(detector.onPointerUp({ x: 120, y: 226, timeMs: 2050 }, bounds)).toBeNull();

    // Purely horizontal left-button drag >= 5px (dy = 0) -> immediate drag without 28px stall
    detector.onPointerDown({ x: 110, y: 220, timeMs: 3000 });
    expect(detector.onPointerMove({ x: 115, y: 220, timeMs: 3020 }, bounds)).toEqual({
      kind: "drag",
      zone: "body",
    });
    expect(detector.onPointerUp({ x: 115, y: 220, timeMs: 3040 }, bounds)).toBeNull();

    // Smooth downward hair brushing on head without holding button -> triggers stroke
    expect(detector.onHoverMove({ x: 120, y: 80, timeMs: 4200 }, bounds)).toBeNull();
    expect(detector.onHoverMove({ x: 122, y: 102, timeMs: 4230 }, bounds)).toBeNull();
    expect(detector.onHoverMove({ x: 124, y: 124, timeMs: 4260 }, bounds)).toEqual({
      kind: "stroke",
      zone: "head",
    });

    // Smooth hair brushing on lower bangs & side hair strands (normY 0.45..0.64, normX 0.35) -> triggers head stroke
    expect(detector.onHoverMove({ x: 90, y: 168, timeMs: 5400 }, bounds)).toBeNull();
    expect(detector.onHoverMove({ x: 90, y: 186, timeMs: 5430 }, bounds)).toBeNull();
    expect(detector.onHoverMove({ x: 90, y: 204, timeMs: 5460 }, bounds)).toEqual({
      kind: "stroke",
      zone: "head",
    });

    // Docked peek mode allows hair brushing across exposed head & side hair (up to normY 0.72)
    expect(detector.onHoverMove({ x: 120, y: 190, timeMs: 6600 }, bounds, true)).toBeNull();
    expect(detector.onHoverMove({ x: 120, y: 208, timeMs: 6630 }, bounds, true)).toBeNull();
    expect(detector.onHoverMove({ x: 120, y: 226, timeMs: 6660 }, bounds, true)).toEqual({
      kind: "stroke",
      zone: "head",
    });
  });
});
