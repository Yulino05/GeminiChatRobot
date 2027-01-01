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
const HOVER_STROKE_MIN_STEP_PX = 4;
const HOVER_STROKE_MIN_TRAVEL_PX = 36;
const HOVER_STROKE_MIN_REVERSALS = 2;
const HOVER_STROKE_IDLE_RESET_MS = 600;
const HOVER_STROKE_COOLDOWN_MS = 900;

/**
 * Distinguishes `tap`, `double_tap`, `drag` (left button >= 5px), and
 * pointer-up hover rubbing `stroke` (hovering back-and-forth without holding left button)
 * so dragging starts immediately with zero conflict.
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
   * Tracks unpressed hover rubbing across the sprite (especially head/cheek)
   * so hair/head stroking is completely decoupled from left-button drag.
   */
  onHoverMove(
    sample: GestureSample,
    bounds: StageBounds,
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
      return null;
    }

    const dx = sample.x - this.hoverLastX;
    const dy = sample.y - this.hoverLastY;
    this.hoverLastX = sample.x;
    this.hoverLastY = sample.y;
    this.hoverLastAtMs = sample.timeMs;

    if (
      Math.abs(dx) >= HOVER_STROKE_MIN_STEP_PX &&
      Math.abs(dx) > Math.abs(dy) * 1.15
    ) {
      const dir = dx > 0 ? 1 : -1;
      this.hoverTravelX += Math.abs(dx);
      if (this.hoverDirection !== 0 && dir !== this.hoverDirection) {
        this.hoverReversals += 1;
      }
      this.hoverDirection = dir;
      if (
        this.hoverReversals >= HOVER_STROKE_MIN_REVERSALS &&
        this.hoverTravelX >= HOVER_STROKE_MIN_TRAVEL_PX &&
        sample.timeMs - this.lastStrokeAtMs >= HOVER_STROKE_COOLDOWN_MS
      ) {
        this.lastStrokeAtMs = sample.timeMs;
        this.hoverDirection = 0;
        this.hoverReversals = 0;
        this.hoverTravelX = 0;
        return {
          kind: "stroke",
          zone: this.computeZone(sample.x, sample.y, bounds),
        };
      }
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
