import type { EnergyBand, TouchZone } from "../types";

export interface SpringConfig {
  stiffness: number;
  damping: number;
  maxOffset: number;
  squashStiffness: number;
  squashDamping: number;
}

export interface SpringState {
  offsetX: number;
  offsetY: number;
  velX: number;
  velY: number;
  scaleX: number;
  scaleY: number;
}

const DEFAULT_SPRING_CONFIG: SpringConfig = {
  stiffness: 240,
  damping: 12,
  maxOffset: 42,
  squashStiffness: 260,
  squashDamping: 13,
};

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

/**
 * Second-order spring-damper physics for tactile Q-bounce on drag, landing, and pokes.
 * Clamps dt <= 0.05s for unconditional numerical stability.
 */
export class SpringDamper2D {
  private readonly cfg: SpringConfig;
  private offsetX = 0;
  private offsetY = 0;
  private velX = 0;
  private velY = 0;
  private targetX = 0;
  private targetY = 0;
  private squash = 0;
  private squashVel = 0;

  constructor(config: Partial<SpringConfig> = {}) {
    this.cfg = { ...DEFAULT_SPRING_CONFIG, ...config };
  }

  setTarget(x: number, y: number): void {
    this.targetX = clamp(x, -this.cfg.maxOffset, this.cfg.maxOffset);
    this.targetY = clamp(y, -this.cfg.maxOffset, this.cfg.maxOffset);
  }

  impulse(vx: number, vy: number, squashImpulse = 0): void {
    if (Number.isFinite(vx)) {
      this.velX = clamp(this.velX + vx, -900, 900);
    }
    if (Number.isFinite(vy)) {
      this.velY = clamp(this.velY + vy, -900, 900);
    }
    if (Number.isFinite(squashImpulse)) {
      this.squashVel = clamp(this.squashVel + squashImpulse, -10, 10);
    }
  }

  update(rawDtSeconds: number): SpringState {
    const dt = Number.isFinite(rawDtSeconds)
      ? clamp(rawDtSeconds, 0, 0.05)
      : 0;
    if (dt > 0) {
      const ax =
        -this.cfg.stiffness * (this.offsetX - this.targetX) -
        this.cfg.damping * this.velX;
      const ay =
        -this.cfg.stiffness * (this.offsetY - this.targetY) -
        this.cfg.damping * this.velY;

      this.velX += ax * dt;
      this.velY += ay * dt;
      this.offsetX = clamp(
        this.offsetX + this.velX * dt,
        -this.cfg.maxOffset,
        this.cfg.maxOffset,
      );
      this.offsetY = clamp(
        this.offsetY + this.velY * dt,
        -this.cfg.maxOffset,
        this.cfg.maxOffset,
      );

      const aSquash =
        -this.cfg.squashStiffness * this.squash -
        this.cfg.squashDamping * this.squashVel;
      this.squashVel += aSquash * dt;
      this.squash = clamp(this.squash + this.squashVel * dt, -0.22, 0.22);
    }

    return this.getState();
  }

  getState(): SpringState {
    const scaleX = 1 + this.squash;
    const scaleY = 1 - this.squash * 0.85;
    return {
      offsetX: this.offsetX,
      offsetY: this.offsetY,
      velX: this.velX,
      velY: this.velY,
      scaleX,
      scaleY,
    };
  }

  isSettled(epsilon = 0.05): boolean {
    return (
      Math.abs(this.offsetX - this.targetX) < epsilon &&
      Math.abs(this.offsetY - this.targetY) < epsilon &&
      Math.abs(this.velX) < epsilon &&
      Math.abs(this.velY) < epsilon &&
      Math.abs(this.squash) < 0.002 &&
      Math.abs(this.squashVel) < 0.01
    );
  }

  reset(): void {
    this.offsetX = 0;
    this.offsetY = 0;
    this.velX = 0;
    this.velY = 0;
    this.targetX = 0;
    this.targetY = 0;
    this.squash = 0;
    this.squashVel = 0;
  }
}

export interface BreathingBlinkSample {
  breathScaleY: number;
  breathOffsetY: number;
  blinkWeight: number;
}

export class BreathingBlinkController {
  private elapsed = 0;
  private blinkTimer = 0;
  private nextBlinkInterval: number;
  private readonly blinkDuration = 0.14;
  private readonly intervalProvider: () => number;

  constructor(intervalProvider?: () => number) {
    this.intervalProvider =
      intervalProvider ?? (() => 3.4 + Math.random() * 2.2);
    this.nextBlinkInterval = Math.max(1.0, this.intervalProvider());
  }

  update(
    rawDtSeconds: number,
    options: { isSleeping?: boolean; energyBand?: EnergyBand } = {},
  ): BreathingBlinkSample {
    const dt = Number.isFinite(rawDtSeconds)
      ? clamp(rawDtSeconds, 0, 0.1)
      : 0;
    const isSleeping = Boolean(options.isSleeping);
    const isLow = options.energyBand === "low";
    const speed = isSleeping ? 1.15 : isLow ? 1.5 : 2.1;
    const amp = isSleeping ? 0.018 : isLow ? 0.014 : 0.012;

    this.elapsed += dt * speed;
    const wave = Math.sin(this.elapsed);
    const breathScaleY = 1 + wave * amp;
    const breathOffsetY = -wave * (isSleeping ? 1.6 : 1.1);

    if (isSleeping) {
      return { breathScaleY, breathOffsetY, blinkWeight: 0 };
    }

    this.blinkTimer += dt;
    let blinkWeight = 0;
    if (this.blinkTimer >= this.nextBlinkInterval) {
      const blinkElapsed = this.blinkTimer - this.nextBlinkInterval;
      if (blinkElapsed >= this.blinkDuration) {
        this.blinkTimer = 0;
        this.nextBlinkInterval = Math.max(1.0, this.intervalProvider());
      } else {
        const phase = blinkElapsed / this.blinkDuration;
        blinkWeight = Math.sin(phase * Math.PI);
      }
    }

    return { breathScaleY, breathOffsetY, blinkWeight };
  }
}

/**
 * Maps normalized sprite coordinates (`normX`, `normY` in `[0, 1]`)
 * to canonical touch zones (`head`, `cheek`, `body`).
 */
export function classifyHitZone(normX: number, normY: number): TouchZone {
  const x = clamp(Number.isFinite(normX) ? normX : 0.5, 0, 1);
  const y = clamp(Number.isFinite(normY) ? normY : 0.5, 0, 1);

  if (y < 0.34) {
    return "head";
  }
  if (y < 0.55 && x >= 0.16 && x <= 0.84) {
    return "cheek";
  }
  return "body";
}
