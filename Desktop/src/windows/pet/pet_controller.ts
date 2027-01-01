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

/**
 * Distinguishes `tap`, `double_tap`, `drag`, and continuous left-right `stroke`
 * gestures over the character sprite bounding box.
 */
export class PetGestureDetector {
  private pointerDown = false;
  private startX = 0;
  private startY = 0;
  private lastX = 0;
  private lastY = 0;
  private dragStarted = false;
  private strokeDirection = 0;
  private strokeReversals = 0;
  private strokeTravelX = 0;
  private strokeTriggered = false;
  private lastTapAtMs = -Infinity;
  private lastTapZone: TouchZone = "head";

  onPointerDown(sample: GestureSample): void {
    this.pointerDown = true;
    this.startX = sample.x;
    this.startY = sample.y;
    this.lastX = sample.x;
    this.lastY = sample.y;
    this.dragStarted = false;
    this.strokeDirection = 0;
    this.strokeReversals = 0;
    this.strokeTravelX = 0;
    this.strokeTriggered = false;
  }

  onPointerMove(
    sample: GestureSample,
    bounds: StageBounds,
  ): DetectedGesture | null {
    if (!this.pointerDown) {
      return null;
    }

    const dx = sample.x - this.lastX;
    const dy = sample.y - this.lastY;
    this.lastX = sample.x;
    this.lastY = sample.y;

    const totalDx = sample.x - this.startX;
    const totalDy = sample.y - this.startY;
    const dist = Math.hypot(totalDx, totalDy);

    // Detect continuous horizontal rubbing (left-right reversals) as `stroke`
    if (Math.abs(dx) >= 4 && Math.abs(dx) > Math.abs(dy) * 1.15) {
      const dir = dx > 0 ? 1 : -1;
      this.strokeTravelX += Math.abs(dx);
      if (this.strokeDirection !== 0 && dir !== this.strokeDirection) {
        this.strokeReversals += 1;
      }
      this.strokeDirection = dir;
      if (
        !this.strokeTriggered &&
        !this.dragStarted &&
        this.strokeReversals >= 2 &&
        this.strokeTravelX >= 36
      ) {
        this.strokeTriggered = true;
        return {
          kind: "stroke",
          zone: this.computeZone(sample.x, sample.y, bounds),
        };
      }
    }

    const isDiagonalOrVerticalDrag = dist >= 10 && Math.abs(totalDy) >= 5;
    const isMonotonicHorizontalDrag =
      this.strokeReversals === 0 && Math.abs(totalDx) >= 28;

    if (
      !this.dragStarted &&
      !this.strokeTriggered &&
      (isDiagonalOrVerticalDrag || isMonotonicHorizontalDrag)
    ) {
      this.dragStarted = true;
      return {
        kind: "drag",
        zone: this.computeZone(sample.x, sample.y, bounds),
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

    if (this.dragStarted || this.strokeTriggered) {
      this.dragStarted = false;
      this.strokeTriggered = false;
      return null;
    }

    const dist = Math.hypot(sample.x - this.startX, sample.y - this.startY);
    if (dist > 10) {
      return null;
    }

    const zone = this.computeZone(sample.x, sample.y, bounds);
    const isDoubleTap =
      sample.timeMs - this.lastTapAtMs <= 340 && this.lastTapZone === zone;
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
    this.strokeTriggered = false;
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
