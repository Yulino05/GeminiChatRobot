import type { ThemeMode, TouchGesture, TouchZone } from "../../types";
import { classifyHitZone } from "../../renderer/physics";

export interface GestureSample {
  x: number;
  y: number;
  timeMs: number;
}

export interface DetectedGesture {
  kind: TouchGesture | "drag";
  zone: TouchZone;
}

export interface StageBounds {
  left: number;
  top: number;
  width: number;
  height: number;
}

const DRAG_THRESHOLD_PX = 5;
const TAP_MAX_DRIFT_PX = 5;
const DOUBLE_TAP_WINDOW_MS = 340;
const HOVER_STROKE_MIN_STEP_PX = 2.5;
const HOVER_STROKE_MAX_STEP_PX = 64;
const HOVER_STROKE_MIN_TRAVEL_PX = 36;
const HOVER_STROKE_MIN_REVERSALS = 2;
const HOVER_STROKE_HAIR_DISTANCE_PX = 32;
const HOVER_STROKE_IDLE_RESET_MS = 650;
const HOVER_STROKE_COOLDOWN_MS = 850;

/**
 * Hair/head petting region spanning ears, crown, bangs, and twin side hair strands
 * (plus full exposed head/hair in side-docked peek mode).
 */
export function isInHairStrokeRegion(
  normX: number,
  normY: number,
  docked = false,
): boolean {
  if (normY < 0 || normX < 0 || normX > 1) {
    return false;
  }
  if (docked) {
    return normY <= 0.72;
  }
  if (normY <= 0.52) {
    return true;
  }
  if (normY <= 0.69 && (normX <= 0.45 || normX >= 0.55)) {
    return true;
  }
  return false;
}

/**
 * Distinguishes `tap`, `double_tap`, `drag` (left button >= 5px), and
 * pointer-up hover rubbing/brushing `stroke` (supports both back-and-forth rubbing
 * and smooth downward hair stroking without holding the left button).
 */
export class PetGestureDetector {
  private pointerDown = false;
  private startX = 0;
  private startY = 0;
  private dragStarted = false;
  private lastTapAtMs = -Infinity;
  private lastTapZone: TouchZone = "head";

  // Hover-stroke tracking (buttons === 0)
  private hoverLastX: number | null = null;
  private hoverLastY: number | null = null;
  private hoverLastAtMs = -Infinity;
  private hoverDirection = 0;
  private hoverReversals = 0;
  private hoverTravelX = 0;
  private hoverHairDist = 0;
  private lastStrokeAtMs = -Infinity;

  onPointerDown(sample: GestureSample): void {
    this.pointerDown = true;
    this.startX = sample.x;
    this.startY = sample.y;
    this.dragStarted = false;
    this.resetHoverStroke();
  }

  onPointerMove(
    sample: GestureSample,
    bounds: StageBounds,
  ): DetectedGesture | null {
    if (!this.pointerDown) {
      return null;
    }

    const dist = Math.hypot(sample.x - this.startX, sample.y - this.startY);
    if (!this.dragStarted && dist >= DRAG_THRESHOLD_PX) {
      this.dragStarted = true;
      return {
        kind: "drag",
        zone: this.computeZone(sample.x, sample.y, bounds),
      };
    }

    return null;
  }

  /**
   * Tracks unpressed hover rubbing or smooth hair brushing across the sprite
   * so petting feels responsive and is completely decoupled from left-button drag.
   */
  onHoverMove(
    sample: GestureSample,
    bounds: StageBounds,
    docked = false,
  ): DetectedGesture | null {
    if (this.pointerDown) {
      return null;
    }
    if (
      this.hoverLastX === null ||
      this.hoverLastY === null ||
      sample.timeMs - this.hoverLastAtMs > HOVER_STROKE_IDLE_RESET_MS
    ) {
      this.hoverLastX = sample.x;
      this.hoverLastY = sample.y;
      this.hoverLastAtMs = sample.timeMs;
      this.hoverDirection = 0;
      this.hoverReversals = 0;
      this.hoverTravelX = 0;
      this.hoverHairDist = 0;
      return null;
    }

    const dx = sample.x - this.hoverLastX;
    const dy = sample.y - this.hoverLastY;
    this.hoverLastX = sample.x;
    this.hoverLastY = sample.y;
    this.hoverLastAtMs = sample.timeMs;

    const step = Math.hypot(dx, dy);
    if (step < HOVER_STROKE_MIN_STEP_PX || step > HOVER_STROKE_MAX_STEP_PX) {
      return null;
    }

    const normX = (sample.x - bounds.left) / Math.max(1, bounds.width);
    const normY = (sample.y - bounds.top) / Math.max(1, bounds.height);
    const zone = classifyHitZone(normX, normY);

    // 1. Back-and-forth horizontal rubbing anywhere on the character
    if (Math.abs(dx) >= 4 && Math.abs(dx) > Math.abs(dy) * 1.15) {
      const dir = dx > 0 ? 1 : -1;
      this.hoverTravelX += Math.abs(dx);
      if (this.hoverDirection !== 0 && dir !== this.hoverDirection) {
        this.hoverReversals += 1;
      }
      this.hoverDirection = dir;
    }

    // 2. Smooth continuous hair brushing across crown, ears, bangs, and side hair strands
    // (downward strokes earn a 1.25x bonus; pure horizontal cheek rubs stay on path #1).
    const inHairRegion = isInHairStrokeRegion(normX, normY, docked);
    const isHairBrushMotion =
      zone === "head" || dy > 1.5 || Math.abs(dy) >= Math.abs(dx) * 0.45;
    if (inHairRegion && isHairBrushMotion) {
      const weight = dy > 0 ? 1.25 : 1.0;
      this.hoverHairDist += step * weight;
    }

    const horizontalRubReady =
      this.hoverReversals >= HOVER_STROKE_MIN_REVERSALS &&
      this.hoverTravelX >= HOVER_STROKE_MIN_TRAVEL_PX;
    const hairBrushReady = this.hoverHairDist >= HOVER_STROKE_HAIR_DISTANCE_PX;

    if (
      (horizontalRubReady || hairBrushReady) &&
      sample.timeMs - this.lastStrokeAtMs >= HOVER_STROKE_COOLDOWN_MS
    ) {
      this.lastStrokeAtMs = sample.timeMs;
      this.hoverDirection = 0;
      this.hoverReversals = 0;
      this.hoverTravelX = 0;
      this.hoverHairDist = 0;
      return {
        kind: "stroke",
        zone: hairBrushReady && !horizontalRubReady ? "head" : zone,
      };
    }

    return null;
  }

  onPointerUp(
    sample: GestureSample,
    bounds: StageBounds,
  ): DetectedGesture | null {
    if (!this.pointerDown) {
      return null;
    }
    this.pointerDown = false;

    if (this.dragStarted) {
      this.dragStarted = false;
      return null;
    }

    const dist = Math.hypot(sample.x - this.startX, sample.y - this.startY);
    if (dist >= TAP_MAX_DRIFT_PX) {
      return null;
    }

    const zone = this.computeZone(sample.x, sample.y, bounds);
    const isDoubleTap =
      sample.timeMs - this.lastTapAtMs <= DOUBLE_TAP_WINDOW_MS &&
      this.lastTapZone === zone;
    this.lastTapAtMs = isDoubleTap ? -Infinity : sample.timeMs;
    this.lastTapZone = zone;

    return {
      kind: isDoubleTap ? "double_tap" : "tap",
      zone,
    };
  }

  /** Marks that the native Win32 host promoted this press into a drag, preventing false tap on release. */
  markExternalDrag(): void {
    if (this.pointerDown) {
      this.dragStarted = true;
    }
  }

  cancel(): void {
    this.pointerDown = false;
    this.dragStarted = false;
    this.resetHoverStroke();
  }

  private resetHoverStroke(): void {
    this.hoverLastX = null;
    this.hoverLastY = null;
    this.hoverLastAtMs = -Infinity;
    this.hoverDirection = 0;
    this.hoverReversals = 0;
    this.hoverTravelX = 0;
    this.hoverHairDist = 0;
  }

  private computeZone(x: number, y: number, bounds: StageBounds): TouchZone {
    const normX = (x - bounds.left) / Math.max(1, bounds.width);
    const normY = (y - bounds.top) / Math.max(1, bounds.height);
    return classifyHitZone(normX, normY);
  }
}

export function isNightHour(date: Date = new Date()): boolean {
  const hour = date.getHours();
  return hour >= 22 || hour < 6;
}

export function applyDocumentTheme(
  themeMode: ThemeMode,
  nightDimActive: boolean,
): void {
  if (typeof document === "undefined") {
    return;
  }
  const root = document.documentElement;
  if (themeMode === "system") {
    root.removeAttribute("data-theme");
  } else {
    root.setAttribute("data-theme", themeMode);
  }
  root.setAttribute("data-night-dim", nightDimActive ? "true" : "false");
}
