/**
 * Lightweight Canvas 2D visual effects layer for the desktop pet:
 * - Floating hearts, glowing 4-point stars, musical notes/Zzz glyphs, and bokeh dust
 * - Ground & air shockwave rings (landing bounce, feeding, taps)
 * - Rising stroked text popups ("♥", "呼噜~", "+美味 ✦")
 * - Procedural breath-synced sleep bubble when napping/sleeping
 *
 * Strictly bounded (`MAX_PARTICLES = 120`, zero DOM allocations per frame).
 */

export type FxParticleKind = "heart" | "star" | "glyph" | "bokeh";

interface FxParticle {
  kind: FxParticleKind;
  x: number;
  y: number;
  vx: number;
  vy: number;
  size: number;
  alpha: number;
  age: number;
  life: number;
  rotation: number;
  rotSpeed: number;
  color: string;
  glyph?: string;
  gravity: number;
  drag: number;
}

interface FxShockwave {
  x: number;
  y: number;
  rx: number;
  ry: number;
  maxRx: number;
  maxRy: number;
  age: number;
  life: number;
  color: string;
}

interface FxPopup {
  x: number;
  y: number;
  vy: number;
  text: string;
  color: string;
  age: number;
  life: number;
}

const MAX_PARTICLES = 120;
const MAX_SHOCKWAVES = 8;
const MAX_POPUPS = 6;

const HEART_COLORS = ["#ff88c6", "#ffa8d8", "#f497da", "#ff77a8"] as const;
const STAR_COLORS = ["#ffe28a", "#9ec5ff", "#f6a9e0", "#c9b6ff"] as const;
const DUST_COLORS = ["#dce8ff", "#f7d4ec", "#ffe8b0"] as const;

function pickRandom<T>(list: readonly T[]): T {
  return list[Math.floor(Math.random() * list.length)] ?? list[0];
}

export class PetFxLayer {
  private particles: FxParticle[] = [];
  private shockwaves: FxShockwave[] = [];
  private popups: FxPopup[] = [];
  private sleepZzzTimer = 0;

  hasActiveEffects(): boolean {
    return (
      this.particles.length > 0 ||
      this.shockwaves.length > 0 ||
      this.popups.length > 0
    );
  }

  clear(): void {
    this.particles.length = 0;
    this.shockwaves.length = 0;
    this.popups.length = 0;
    this.sleepZzzTimer = 0;
  }

  spawnStrokeBurst(x: number, y: number): void {
    for (let i = 0; i < 3; i += 1) {
      const kind: FxParticleKind = i === 0 ? "heart" : i === 1 ? "star" : "glyph";
      this.pushParticle({
        kind,
        x: x + (Math.random() - 0.5) * 32,
        y: y + (Math.random() - 0.5) * 16,
        vx: (Math.random() - 0.5) * 28,
        vy: -38 - Math.random() * 28,
        size: kind === "heart" ? 7 + Math.random() * 3 : 6 + Math.random() * 3,
        alpha: 0.96,
        age: 0,
        life: 0.82 + Math.random() * 0.35,
        rotation: (Math.random() - 0.5) * 0.35,
        rotSpeed: (Math.random() - 0.5) * 1.4,
        color: kind === "heart" ? pickRandom(HEART_COLORS) : pickRandom(STAR_COLORS),
        glyph: kind === "glyph" ? (Math.random() > 0.5 ? "♪" : "♫") : undefined,
        gravity: -8,
        drag: 0.96,
      });
    }
    this.pushPopup({
      x: x + (Math.random() - 0.5) * 18,
      y: y - 14,
      vy: -26,
      text: Math.random() > 0.45 ? "♥" : "呼噜~",
      color: "#ff9ed4",
      age: 0,
      life: 0.95,
    });
  }

  spawnTapBurst(x: number, y: number, doubleTap: boolean): void {
    const count = doubleTap ? 7 : 4;
    for (let i = 0; i < count; i += 1) {
      const angle = (Math.PI * 2 * i) / count + (Math.random() - 0.5) * 0.4;
      const speed = (doubleTap ? 58 : 42) + Math.random() * 26;
      const kind: FxParticleKind =
        doubleTap && i % 2 === 0 ? "heart" : i % 2 === 0 ? "star" : "bokeh";
      this.pushParticle({
        kind,
        x,
        y,
        vx: Math.cos(angle) * speed,
        vy: Math.sin(angle) * speed - 18,
        size: 5 + Math.random() * 3.5,
        alpha: 0.95,
        age: 0,
        life: 0.65 + Math.random() * 0.3,
        rotation: Math.random() * Math.PI,
        rotSpeed: (Math.random() - 0.5) * 3.2,
        color: kind === "heart" ? pickRandom(HEART_COLORS) : pickRandom(STAR_COLORS),
        gravity: 34,
        drag: 0.94,
      });
    }
    if (doubleTap) {
      this.pushShockwave({
        x,
        y,
        rx: 10,
        ry: 10,
        maxRx: 44,
        maxRy: 44,
        age: 0,
        life: 0.42,
        color: "#f5a6d8",
      });
      this.pushPopup({
        x,
        y: y - 16,
        vy: -30,
        text: "✦",
        color: "#ffe28a",
        age: 0,
        life: 0.85,
      });
    }
  }

  spawnFeedBurst(x: number, y: number): void {
    for (let i = 0; i < 9; i += 1) {
      const angle = -Math.PI * 0.15 - Math.random() * Math.PI * 0.7;
      const speed = 46 + Math.random() * 54;
      const kind: FxParticleKind =
        i % 3 === 0 ? "heart" : i % 3 === 1 ? "star" : "bokeh";
      this.pushParticle({
        kind,
        x: x + (Math.random() - 0.5) * 24,
        y: y + (Math.random() - 0.5) * 14,
        vx: Math.cos(angle) * speed,
        vy: Math.sin(angle) * speed - 10,
        size: 5.5 + Math.random() * 4,
        alpha: 0.98,
        age: 0,
        life: 0.85 + Math.random() * 0.4,
        rotation: Math.random() * Math.PI,
        rotSpeed: (Math.random() - 0.5) * 2.8,
        color: kind === "heart" ? pickRandom(HEART_COLORS) : pickRandom(STAR_COLORS),
        gravity: 52,
        drag: 0.95,
      });
    }
    this.pushShockwave({
      x,
      y: y + 10,
      rx: 14,
      ry: 8,
      maxRx: 66,
      maxRy: 26,
      age: 0,
      life: 0.48,
      color: "#ffe28a",
    });
    this.pushPopup({
      x,
      y: y - 22,
      vy: -28,
      text: "+美味 ✦",
      color: "#ffe496",
      age: 0,
      life: 1.05,
    });
  }

  spawnDragSparkle(x: number, y: number, vx: number, vy: number): void {
    this.pushParticle({
      kind: Math.random() > 0.35 ? "star" : "bokeh",
      x: x + (Math.random() - 0.5) * 26,
      y: y + (Math.random() - 0.5) * 26,
      vx: -vx * 0.25 + (Math.random() - 0.5) * 16,
      vy: -vy * 0.2 + (Math.random() - 0.5) * 14,
      size: 4 + Math.random() * 3,
      alpha: 0.85,
      age: 0,
      life: 0.45 + Math.random() * 0.25,
      rotation: Math.random() * Math.PI,
      rotSpeed: (Math.random() - 0.5) * 3,
      color: pickRandom(STAR_COLORS),
      gravity: 12,
      drag: 0.93,
    });
  }

  spawnLandingImpact(footX: number, footY: number): void {
    this.pushShockwave({
      x: footX,
      y: footY,
      rx: 16,
      ry: 4,
      maxRx: 78,
      maxRy: 16,
      age: 0,
      life: 0.42,
      color: "#b4d2ff",
    });
    for (const dir of [-1, 1]) {
      for (let i = 0; i < 3; i += 1) {
        this.pushParticle({
          kind: i === 0 ? "star" : "bokeh",
          x: footX + dir * (12 + i * 7),
          y: footY - 3,
          vx: dir * (36 + Math.random() * 38),
          vy: -14 - Math.random() * 24,
          size: 4 + Math.random() * 3.5,
          alpha: 0.86,
          age: 0,
          life: 0.48 + Math.random() * 0.22,
          rotation: Math.random() * Math.PI,
          rotSpeed: dir * 2.5,
          color: pickRandom(DUST_COLORS),
          gravity: 48,
          drag: 0.92,
        });
      }
    }
  }

  update(
    dtSec: number,
    options: { isSleeping?: boolean; sleepOriginX?: number; sleepOriginY?: number } = {},
  ): void {
    const dt = Math.max(0, Math.min(0.05, Number.isFinite(dtSec) ? dtSec : 0));
    if (dt <= 0) {
      return;
    }

    if (options.isSleeping && options.sleepOriginX !== undefined && options.sleepOriginY !== undefined) {
      this.sleepZzzTimer += dt;
      if (this.sleepZzzTimer >= 1.15) {
        this.sleepZzzTimer = 0;
        this.pushParticle({
          kind: "glyph",
          x: options.sleepOriginX + (Math.random() - 0.5) * 10,
          y: options.sleepOriginY,
          vx: 10 + Math.random() * 8,
          vy: -20 - Math.random() * 10,
          size: 11 + Math.random() * 4,
          alpha: 0.88,
          age: 0,
          life: 1.75,
          rotation: -0.12,
          rotSpeed: 0.14,
          color: "#c8dcff",
          glyph: Math.random() > 0.35 ? "Z" : "z",
          gravity: -2,
          drag: 0.99,
        });
      }
    } else {
      this.sleepZzzTimer = 0;
    }

    const dragPow = dt * 60;
    for (let i = this.particles.length - 1; i >= 0; i -= 1) {
      const p = this.particles[i];
      p.age += dt;
      if (p.age >= p.life) {
        this.particles.splice(i, 1);
        continue;
      }
      const damp = Math.pow(p.drag, dragPow);
      p.vx *= damp;
      p.vy = p.vy * damp + p.gravity * dt;
      p.x += p.vx * dt;
      p.y += p.vy * dt;
      p.rotation += p.rotSpeed * dt;
    }

    for (let i = this.shockwaves.length - 1; i >= 0; i -= 1) {
      const sw = this.shockwaves[i];
      sw.age += dt;
      if (sw.age >= sw.life) {
        this.shockwaves.splice(i, 1);
        continue;
      }
      const t = 1 - Math.pow(1 - sw.age / sw.life, 3);
      sw.rx = 10 + (sw.maxRx - 10) * t;
      sw.ry = 4 + (sw.maxRy - 4) * t;
    }

    for (let i = this.popups.length - 1; i >= 0; i -= 1) {
      const pop = this.popups[i];
      pop.age += dt;
      if (pop.age >= pop.life) {
        this.popups.splice(i, 1);
        continue;
      }
      pop.y += pop.vy * dt;
      pop.vy *= Math.pow(0.95, dragPow);
    }
  }

  render(
    ctx: CanvasRenderingContext2D,
    width: number,
    height: number,
    dpr: number,
    sleepBubble?: { x: number; y: number; breathWave: number } | null,
  ): void {
    ctx.save();
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    // 1. Shockwaves
    for (const sw of this.shockwaves) {
      const t = sw.age / sw.life;
      const alpha = Math.max(0, (1 - t) * 0.65);
      ctx.save();
      ctx.globalAlpha = alpha;
      ctx.strokeStyle = sw.color;
      ctx.lineWidth = Math.max(1, 2.2 * (1 - t));
      ctx.beginPath();
      ctx.ellipse(sw.x, sw.y, sw.rx, sw.ry, 0, 0, Math.PI * 2);
      ctx.stroke();
      ctx.restore();
    }

    // 2. Breath-synced sleep bubble
    if (sleepBubble) {
      const r = 7 + (sleepBubble.breathWave * 0.5 + 0.5) * 6.5;
      ctx.save();
      const grad = ctx.createRadialGradient(
        sleepBubble.x - r * 0.3,
        sleepBubble.y - r * 0.3,
        r * 0.1,
        sleepBubble.x,
        sleepBubble.y,
        r,
      );
      grad.addColorStop(0, "rgba(255, 255, 255, 0.72)");
      grad.addColorStop(0.55, "rgba(182, 214, 255, 0.34)");
      grad.addColorStop(1, "rgba(164, 198, 255, 0.12)");
      ctx.fillStyle = grad;
      ctx.strokeStyle = "rgba(220, 236, 255, 0.65)";
      ctx.lineWidth = 1.1;
      ctx.beginPath();
      ctx.arc(sleepBubble.x, sleepBubble.y, r, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
      ctx.restore();
    }

    // 3. Particles
    for (const p of this.particles) {
      const t = p.age / p.life;
      const fadeIn = Math.min(1, t * 5);
      const fadeOut = 1 - Math.pow(t, 2);
      const alpha = Math.max(0, p.alpha * fadeIn * fadeOut);
      if (alpha <= 0.01) {
        continue;
      }

      ctx.save();
      ctx.globalAlpha = alpha;
      ctx.translate(p.x, p.y);
      ctx.rotate(p.rotation);

      if (p.kind === "heart") {
        this.drawHeart(ctx, p.size, p.color);
      } else if (p.kind === "star") {
        this.drawFourPointStar(ctx, p.size, p.color);
      } else if (p.kind === "glyph") {
        ctx.fillStyle = p.color;
        ctx.font = `700 ${Math.round(p.size)}px "Segoe UI Variable", "Segoe UI", sans-serif`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(p.glyph ?? "♪", 0, 0);
      } else {
        const grad = ctx.createRadialGradient(0, 0, 0, 0, 0, p.size);
        grad.addColorStop(0, p.color);
        grad.addColorStop(1, "rgba(255, 255, 255, 0)");
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.arc(0, 0, p.size, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.restore();
    }

    // 4. Floating text popups
    for (const pop of this.popups) {
      const t = pop.age / pop.life;
      const alpha = Math.max(0, Math.min(1, t * 5) * (1 - t * t));
      ctx.save();
      ctx.globalAlpha = alpha;
      ctx.font = `700 12px "Segoe UI Variable", "Microsoft YaHei UI", sans-serif`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.lineWidth = 3;
      ctx.strokeStyle = "rgba(18, 22, 48, 0.72)";
      ctx.strokeText(pop.text, pop.x, pop.y);
      ctx.fillStyle = pop.color;
      ctx.fillText(pop.text, pop.x, pop.y);
      ctx.restore();
    }

    ctx.restore();
  }

  private drawHeart(
    ctx: CanvasRenderingContext2D,
    size: number,
    color: string,
  ): void {
    const s = size * 0.55;
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.moveTo(0, s * 0.9);
    ctx.bezierCurveTo(-s * 1.4, -s * 0.1, -s * 0.95, -s * 1.25, 0, -s * 0.45);
    ctx.bezierCurveTo(s * 0.95, -s * 1.25, s * 1.4, -s * 0.1, 0, s * 0.9);
    ctx.closePath();
    ctx.fill();
  }

  private drawFourPointStar(
    ctx: CanvasRenderingContext2D,
    size: number,
    color: string,
  ): void {
    const outer = size;
    const inner = size * 0.32;
    ctx.fillStyle = color;
    ctx.beginPath();
    for (let i = 0; i < 8; i += 1) {
      const r = i % 2 === 0 ? outer : inner;
      const a = (Math.PI * i) / 4;
      const px = Math.cos(a) * r;
      const py = Math.sin(a) * r;
      if (i === 0) {
        ctx.moveTo(px, py);
      } else {
        ctx.lineTo(px, py);
      }
    }
    ctx.closePath();
    ctx.fill();
  }

  private pushParticle(p: FxParticle): void {
    if (this.particles.length >= MAX_PARTICLES) {
      this.particles.shift();
    }
    this.particles.push(p);
  }

  private pushShockwave(sw: FxShockwave): void {
    if (this.shockwaves.length >= MAX_SHOCKWAVES) {
      this.shockwaves.shift();
    }
    this.shockwaves.push(sw);
  }

  private pushPopup(pop: FxPopup): void {
    if (this.popups.length >= MAX_POPUPS) {
      this.popups.shift();
    }
    this.popups.push(pop);
  }
}
