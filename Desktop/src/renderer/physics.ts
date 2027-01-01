import type { EnergyBand, TouchZone } from "../types";

export interface SpringConfig {
  stiffness: number;
  damping: number;
  maxOffset: number;
  squashStiffness: number;
  squashDamping: number;
  tiltStiffness: number;
  tiltDamping: number;
  maxTiltDeg: number;
}

export interface SpringState {
  offsetX: number;
  offsetY: number;
  velX: number;
  velY: number;
  scaleX: number;
  scaleY: number;
  tiltDeg: number;
  tiltVel: number;
}

const DEFAULT_SPRING_CONFIG: SpringConfig = {
  stiffness: 240,
  damping: 12,
  maxOffset: 42,
  squashStiffness: 260,
  squashDamping: 13,
  tiltStiffness: 195,
  tiltDamping: 14,
  maxTiltDeg: 22,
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
  private tiltDeg = 0;
  private tiltVel = 0;
  private targetTiltDeg = 0;

  constructor(config: Partial<SpringConfig> = {}) {
    this.cfg = { ...DEFAULT_SPRING_CONFIG, ...config };
  }

  setTarget(x: number, y: number): void {
    this.targetX = clamp(x, -this.cfg.maxOffset, this.cfg.maxOffset);
    this.targetY = clamp(y, -this.cfg.maxOffset, this.cfg.maxOffset);
  }

  setTiltTarget(deg: number): void {
    if (Number.isFinite(deg)) {
      this.targetTiltDeg = clamp(
        deg,
        -this.cfg.maxTiltDeg,
        this.cfg.maxTiltDeg,
      );
    }
  }

  tiltImpulse(velDegPerSec: number): void {
    if (Number.isFinite(velDegPerSec)) {
      this.tiltVel = clamp(this.tiltVel + velDegPerSec, -420, 420);
    }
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

      const aTilt =
        -this.cfg.tiltStiffness * (this.tiltDeg - this.targetTiltDeg) -
        this.cfg.tiltDamping * this.tiltVel;
      this.tiltVel += aTilt * dt;
      this.tiltDeg = clamp(
        this.tiltDeg + this.tiltVel * dt,
        -this.cfg.maxTiltDeg,
        this.cfg.maxTiltDeg,
      );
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
      tiltDeg: this.tiltDeg,
      tiltVel: this.tiltVel,
    };
  }

  isSettled(epsilon = 0.05): boolean {
    return (
      Math.abs(this.offsetX - this.targetX) < epsilon &&
      Math.abs(this.offsetY - this.targetY) < epsilon &&
      Math.abs(this.velX) < epsilon &&
      Math.abs(this.velY) < epsilon &&
      Math.abs(this.squash) < 0.002 &&
      Math.abs(this.squashVel) < 0.01 &&
      Math.abs(this.tiltDeg - this.targetTiltDeg) < 0.08 &&
      Math.abs(this.tiltVel) < 0.2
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
    this.tiltDeg = 0;
    this.tiltVel = 0;
    this.targetTiltDeg = 0;
  }
}

export interface BreathingBlinkSample {
  breathScaleY: number;
  breathOffsetY: number;
  breathOffsetX: number;
  breathWave: number;
  blinkWeight: number;
}

export class BreathingBlinkController {
  private elapsed = 0;
  private blinkTimer = 0;
  private nextBlinkInterval: number;
  private doubleBlinkActive = false;
  private readonly blinkDuration = 0.16;
  private readonly doubleBlinkTotal = 0.39;
  private readonly intervalProvider: () => number;

  constructor(intervalProvider?: () => number) {
    this.intervalProvider =
      intervalProvider ?? (() => 3.2 + Math.random() * 2.8);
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
    const speed = isSleeping ? 1.3 : isLow ? 1.55 : 1.95;
    const amp = isSleeping ? 0.0126 : isLow ? 0.0098 : 0.0105;

    this.elapsed += dt * speed;
    const wave = Math.sin(this.elapsed);
    const breathScaleY = 1 + wave * amp;
    const breathOffsetY = -wave * (isSleeping ? 1.33 : 0.98);
    const breathOffsetX = Math.sin(this.elapsed * 0.5) * (isSleeping ? 0.35 : 0.595);

    if (isSleeping) {
      return {
        breathScaleY,
        breathOffsetY,
        breathOffsetX,
        breathWave: wave,
        blinkWeight: 0,
      };
    }

    this.blinkTimer += dt;
    let blinkWeight = 0;
    if (this.blinkTimer >= this.nextBlinkInterval) {
      const blinkElapsed = this.blinkTimer - this.nextBlinkInterval;
      const totalDur = this.doubleBlinkActive
        ? this.doubleBlinkTotal
        : this.blinkDuration;
      if (blinkElapsed >= totalDur) {
        this.blinkTimer = 0;
        this.nextBlinkInterval = Math.max(1.0, this.intervalProvider());
        this.doubleBlinkActive = Math.random() < 0.2;
      } else if (blinkElapsed < this.blinkDuration) {
        blinkWeight = Math.sin((blinkElapsed / this.blinkDuration) * Math.PI);
      } else if (
        this.doubleBlinkActive &&
        blinkElapsed >= this.doubleBlinkTotal - this.blinkDuration
      ) {
        const secondElapsed =
          blinkElapsed - (this.doubleBlinkTotal - this.blinkDuration);
        blinkWeight = Math.sin((secondElapsed / this.blinkDuration) * Math.PI);
      }
    }

    return {
      breathScaleY,
      breathOffsetY,
      breathOffsetX,
      breathWave: wave,
      blinkWeight,
    };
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
