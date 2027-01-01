import {
  createFallbackStaticManifest,
  type AssetPackBundle,
  type AssetPackManifest,
  type ClipSpec,
  type DesktopStateSnapshot,
  type EdgeDockSide,
  type TouchGesture,
  type TouchZone,
} from "../types";
import { PetAudioPlayer } from "./audio";
import {
  WorkerBitmapDecodeClient,
  type BitmapDecodeClient,
} from "./decode_client";
import type {
  PetRenderer,
  RenderMetrics,
  RendererMountOptions,
  TriggerClipOptions,
} from "./interface";
import {
  DEFAULT_BITMAP_LRU_CAPACITY,
  ImageBitmapLruCache,
  type CloseableBitmap,
} from "./lru_cache";
import { BreathingBlinkController, SpringDamper2D } from "./physics";
import {
  PetActionStateMachine,
  resolveClipForState,
} from "./state_machine";

export const HIT_ALPHA_THRESHOLD = 16;
const CROSS_DISSOLVE_SECONDS = 0.16;

function joinAssetUrl(baseUrl: string, relPath: string): string {
  const cleanBase = baseUrl.replace(/\/+$/, "");
  const cleanRel = relPath.replace(/^\/+/, "");
  return cleanBase ? `${cleanBase}/${cleanRel}` : `./${cleanRel}`;
}

function getDrawableSource(bitmap: CloseableBitmap): CanvasImageSource {
  const maybeWrapped = bitmap as CloseableBitmap & {
    _canvas?: HTMLCanvasElement;
  };
  if (maybeWrapped._canvas) {
    return maybeWrapped._canvas;
  }
  return bitmap as unknown as CanvasImageSource;
}

export class SpriteCanvasRenderer implements PetRenderer {
  readonly kind = "sprite" as const;

  private stageCanvas: HTMLCanvasElement | null = null;
  private stageCtx: CanvasRenderingContext2D | null = null;
  private contactCanvas: HTMLCanvasElement | null = null;
  private contactCtx: CanvasRenderingContext2D | null = null;
  private hitCanvas: HTMLCanvasElement | null = null;
  private hitCtx: CanvasRenderingContext2D | null = null;
  private prevBufferCanvas: HTMLCanvasElement | null = null;
  private prevBufferCtx: CanvasRenderingContext2D | null = null;

  private width = 340;
  private height = 380;
  private paddingTop = 76;
  private paddingBottom = 34;
  private paddingX = 24;
  private dpr = 1;

  private manifest: AssetPackManifest = createFallbackStaticManifest();
  private assetBaseUrl = "./assets";
  private stateMachine: PetActionStateMachine;
  private cache: ImageBitmapLruCache<CloseableBitmap>;
  private decodeClient: BitmapDecodeClient;
  private ownsDecodeClient = true;
  private audioPlayer: PetAudioPlayer;

  private readonly spring = new SpringDamper2D();
  private readonly breathing = new BreathingBlinkController();

  private snapshot: DesktopStateSnapshot | null = null;
  private docked = false;
  private dockSide: EdgeDockSide = "right";
  private dragging = false;
  private paused = false;
  private nightDim = false;
  private disposed = false;

  private rafId: number | null = null;
  private lastTickMs = 0;
  private smoothedFps = 0;
  private dissolveProgress = 1;
  private lastDrawnClipId = "";
  private packGeneration = 0;
  private pendingDecodeKeys = new Set<string>();
  private videoElements = new Map<string, HTMLVideoElement>();
  private activeVideoKey: string | null = null;
  private lastDrawRect: { x: number; y: number; w: number; h: number } | null = null;

  constructor() {
    this.stateMachine = new PetActionStateMachine(this.manifest, "idle");
    this.cache = new ImageBitmapLruCache(DEFAULT_BITMAP_LRU_CAPACITY);
    this.decodeClient = new WorkerBitmapDecodeClient();
    this.audioPlayer = new PetAudioPlayer();
  }

  async init(options: RendererMountOptions): Promise<void> {
    this.stageCanvas = options.stageCanvas;
    this.contactCanvas = options.contactCanvas;
    this.hitCanvas = options.hitCanvas;
    this.width = options.width;
    this.height = options.height;
    this.paddingTop = options.stagePaddingTop ?? 76;
    this.paddingBottom = options.stagePaddingBottom ?? 34;
    this.paddingX = options.stagePaddingX ?? 24;
    this.dpr =
      options.dpr ??
      (typeof window !== "undefined" ? Math.min(2, window.devicePixelRatio || 1) : 1);

    if (options.decodeClient) {
      if (this.ownsDecodeClient) {
        this.decodeClient.dispose();
      }
      this.decodeClient = options.decodeClient;
      this.ownsDecodeClient = false;
    }
    if (options.audioPlayer) {
      this.audioPlayer = options.audioPlayer;
    }
    if (
      typeof options.maxCacheEntries === "number" &&
      options.maxCacheEntries >= 1
    ) {
      this.cache.clear();
      this.cache = new ImageBitmapLruCache(options.maxCacheEntries);
    }

    this.configureCanvas(this.stageCanvas, this.width, this.height, this.dpr);
    this.configureCanvas(this.contactCanvas, this.width, this.height, this.dpr);
    // Keep hitCanvas at 1:1 logical coordinates for fast, exact cursor alpha sampling.
    this.configureCanvas(this.hitCanvas, this.width, this.height, 1);

    this.stageCtx = this.stageCanvas.getContext("2d");
    this.contactCtx = this.contactCanvas.getContext("2d");
    this.hitCtx = this.hitCanvas.getContext("2d", { willReadFrequently: true });

    if (typeof document !== "undefined") {
      this.prevBufferCanvas = document.createElement("canvas");
      this.configureCanvas(
        this.prevBufferCanvas,
        this.width,
        this.height,
        this.dpr,
      );
      this.prevBufferCtx = this.prevBufferCanvas.getContext("2d");
    }

    this.startLoop();
  }

  async loadPack(bundle: AssetPackBundle): Promise<void> {
    if (this.disposed) {
      return;
    }
    this.packGeneration += 1;
    this.cache.clear();
    this.pendingDecodeKeys.clear();
    this.clearVideos();

    this.manifest = bundle.manifest;
    this.assetBaseUrl = bundle.asset_base_url || "./assets";
    this.audioPlayer.configureFromManifest(this.manifest, this.assetBaseUrl);

    const decision = resolveClipForState(this.manifest, this.snapshot, {
      docked: this.docked,
      dragging: this.dragging,
    });
    this.stateMachine.setManifest(this.manifest, decision.clipId);
    this.lastDrawnClipId = decision.clipId;
    this.dissolveProgress = 1;

    // Preload fallback idle bitmap so frame 0 renders immediately without flicker.
    const fallbackUrl = joinAssetUrl(this.assetBaseUrl, this.manifest.fallbackIdle);
    void this.requestBitmap(fallbackUrl);
    this.prefetchClip(decision.clipId);
  }

  applySnapshot(snapshot: DesktopStateSnapshot): void {
    this.snapshot = snapshot;
    const isSleeping =
      snapshot.activity_mode === "休眠" || snapshot.micro_state.is_sleeping;
    this.audioPlayer.setGateState({ isSleeping });

    const decision = resolveClipForState(this.manifest, snapshot, {
      docked: this.docked,
      dragging: this.dragging,
    });
    this.stateMachine.setBaseClip(decision.clipId);
    const sample = this.stateMachine.transitionTo(decision.clipId, {
      oneShot: decision.oneShot,
    });
    if (sample.clipChanged) {
      this.capturePreviousFrame();
      this.prefetchClip(sample.activeClipId);
    }
  }

  triggerClip(clipId: string, options: TriggerClipOptions = {}): void {
    const sample = this.stateMachine.transitionTo(clipId, options);
    if (sample.clipChanged) {
      this.capturePreviousFrame();
      this.prefetchClip(sample.activeClipId);
    }
  }

  triggerFeed(foodName?: string, actionHint?: string): void {
    const decision = resolveClipForState(this.manifest, this.snapshot, {
      foodName,
      foodActionHint: actionHint,
    });
    this.triggerClip(decision.clipId, {
      immediate: true,
      oneShot: decision.oneShot,
    });
    this.spring.impulse(0, -90, 0.9);
    if (decision.sound) {
      this.audioPlayer.play(decision.sound);
    }
  }

  triggerTouch(zone: TouchZone, gesture: TouchGesture): void {
    const decision = resolveClipForState(this.manifest, this.snapshot, {
      touchZone: zone,
      touchGesture: gesture,
    });
    this.triggerClip(decision.clipId, {
      immediate: true,
      oneShot: decision.oneShot,
    });
    const impulseY = zone === "head" ? 75 : zone === "cheek" ? -45 : 50;
    const impulseX = gesture === "stroke" ? 85 : 0;
    this.spring.impulse(impulseX, impulseY, zone === "head" ? 1.15 : 0.75);
    if (decision.sound) {
      this.audioPlayer.play(decision.sound);
    }
  }

  triggerDrag(active: boolean, deltaX = 0, deltaY = 0): void {
    const wasDragging = this.dragging;
    this.dragging = active;
    if (active) {
      this.spring.setTarget(
        Math.max(-20, Math.min(20, deltaX * 0.25)),
        Math.max(-16, Math.min(16, deltaY * 0.2)),
      );
      if (!wasDragging) {
        const decision = resolveClipForState(this.manifest, this.snapshot, {
          dragging: true,
        });
        this.triggerClip(decision.clipId, { immediate: true });
      }
    } else {
      this.spring.setTarget(0, 0);
      if (wasDragging) {
        this.spring.impulse(0, 140, 1.45);
        const landSound = this.manifest.stateMapping.touch.landSound ?? "land";
        this.audioPlayer.play(landSound);
        const decision = resolveClipForState(this.manifest, this.snapshot, {
          docked: this.docked,
          dragging: false,
        });
        this.triggerClip(decision.clipId, { immediate: false });
      }
    }
  }

  setEdgeDock(docked: boolean, side: EdgeDockSide = "right"): void {
    this.docked = docked;
    this.dockSide = side;
    const decision = resolveClipForState(this.manifest, this.snapshot, {
      docked: this.docked,
      dragging: this.dragging,
    });
    this.stateMachine.setBaseClip(decision.clipId);
    this.triggerClip(decision.clipId, { immediate: true });
  }

  setPaused(paused: boolean): void {
    if (this.paused === paused) {
      return;
    }
    this.paused = paused;
    if (paused) {
      this.stopLoop();
      for (const video of this.videoElements.values()) {
        video.pause();
      }
    } else if (!this.disposed) {
      this.lastTickMs = 0;
      this.startLoop();
    }
  }

  setNightDim(enabled: boolean): void {
    this.nightDim = enabled;
  }

  applyImpulse(vx: number, vy: number, squash = 0.8): void {
    this.spring.impulse(vx, vy, squash);
  }

  sampleHitAlpha(stageX: number, stageY: number): number {
    if (!this.hitCtx) {
      return 0;
    }
    const x = Math.floor(stageX);
    const y = Math.floor(stageY);
    if (x < 0 || y < 0 || x >= this.width || y >= this.height) {
      return 0;
    }
    try {
      const pixel = this.hitCtx.getImageData(x, y, 1, 1).data;
      return pixel[3] ?? 0;
    } catch {
      // Fallback to character center bounding box so a tainted/lost canvas never locks click-through.
      return this.isPointInFallbackHitBox(stageX, stageY) ? 255 : 0;
    }
  }

  private isPointInFallbackHitBox(stageX: number, stageY: number): boolean {
    if (this.lastDrawRect && this.lastDrawRect.w > 1 && this.lastDrawRect.h > 1) {
      const nx = (stageX - this.lastDrawRect.x) / this.lastDrawRect.w;
      const ny = (stageY - this.lastDrawRect.y) / this.lastDrawRect.h;
      return nx >= 0.24 && nx <= 0.76 && ny >= 0.14 && ny <= 0.96;
    }
    const nx = stageX / Math.max(1, this.width);
    const ny = stageY / Math.max(1, this.height);
    return nx >= 0.3 && nx <= 0.7 && ny >= 0.22 && ny <= 0.94;
  }

  getMetrics(): RenderMetrics {
    const sample = this.stateMachine.getState();
    const cacheStats = this.cache.getStats();
    return {
      fps: Math.round(this.smoothedFps),
      currentClipId: sample.activeClipId,
      currentStage: sample.stage,
      assetKind: this.manifest.assetKind,
      cacheSize: cacheStats.size,
      cacheCapacity: cacheStats.capacity,
      paused: this.paused,
      nightDim: this.nightDim,
    };
  }

  dispose(): void {
    this.disposed = true;
    this.packGeneration += 1;
    this.stopLoop();
    this.cache.clear();
    this.pendingDecodeKeys.clear();
    this.clearVideos();
    if (this.ownsDecodeClient) {
      this.decodeClient.dispose();
    }
    this.stageCtx = null;
    this.contactCtx = null;
    this.hitCtx = null;
    this.prevBufferCtx = null;
  }

  private configureCanvas(
    canvas: HTMLCanvasElement,
    logicalW: number,
    logicalH: number,
    scale: number,
  ): void {
    canvas.width = Math.max(1, Math.round(logicalW * scale));
    canvas.height = Math.max(1, Math.round(logicalH * scale));
    canvas.style.width = `${logicalW}px`;
    canvas.style.height = `${logicalH}px`;
  }

  private startLoop(): void {
    if (this.paused || this.disposed || this.rafId !== null) {
      return;
    }
    if (typeof requestAnimationFrame !== "function") {
      return;
    }
    const tick = (nowMs: number) => {
      if (this.paused || this.disposed) {
        this.rafId = null;
        return;
      }
      const dtSec =
        this.lastTickMs > 0 ? Math.min(0.1, (nowMs - this.lastTickMs) / 1000) : 1 / 60;
      this.lastTickMs = nowMs;
      if (dtSec > 0) {
        const instFps = 1 / dtSec;
        this.smoothedFps =
          this.smoothedFps === 0 ? instFps : this.smoothedFps * 0.9 + instFps * 0.1;
      }
      this.renderFrame(dtSec);
      this.rafId = requestAnimationFrame(tick);
    };
    this.rafId = requestAnimationFrame(tick);
  }

  private stopLoop(): void {
    if (this.rafId !== null && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(this.rafId);
    }
    this.rafId = null;
  }

  private renderFrame(dtSec: number): void {
    if (!this.stageCtx || !this.contactCtx || !this.hitCtx) {
      return;
    }

    const sample = this.stateMachine.step(dtSec);
    if (sample.activeClipId !== this.lastDrawnClipId) {
      this.capturePreviousFrame();
      this.lastDrawnClipId = sample.activeClipId;
      this.prefetchClip(sample.activeClipId);
    }

    if (this.dissolveProgress < 1) {
      this.dissolveProgress = Math.min(
        1,
        this.dissolveProgress + dtSec / CROSS_DISSOLVE_SECONDS,
      );
    }

    const springState = this.spring.update(dtSec);
    const breathState = this.breathing.update(dtSec, {
      isSleeping:
        this.snapshot?.activity_mode === "休眠" ||
        this.snapshot?.micro_state?.is_sleeping === true,
      energyBand: this.snapshot?.micro_state?.energy_band,
    });

    const clipSpec =
      this.manifest.clips[sample.activeClipId] ?? this.manifest.clips.idle;

    const usableW = Math.max(40, this.width - this.paddingX * 2);
    const usableH = Math.max(
      40,
      this.height - this.paddingTop - this.paddingBottom,
    );
    const aspect = this.manifest.frameW / Math.max(1, this.manifest.frameH);
    let drawW = usableW;
    let drawH = drawW / aspect;
    if (drawH > usableH) {
      drawH = usableH;
      drawW = drawH * aspect;
    }

    const scale = clipSpec.renderScale;
    const finalW = drawW * scale * springState.scaleX;
    const finalH = drawH * scale * springState.scaleY * breathState.breathScaleY;
    const dockShiftX = this.docked
      ? this.dockSide === "right"
        ? usableW * 0.24
        : -usableW * 0.24
      : 0;
    const centerX = this.width * 0.5 + springState.offsetX + dockShiftX;
    const footY =
      this.height -
      this.paddingBottom +
      clipSpec.renderOffsetY +
      springState.offsetY +
      breathState.breathOffsetY;
    const drawX = centerX - finalW * 0.5;
    const drawY = footY - finalH;
    this.lastDrawRect = { x: drawX, y: drawY, w: finalW, h: finalH };

    // 1. Dedicated bottom contact shadow layer (contactCanvas)
    this.drawContactShadow(centerX, this.height - this.paddingBottom + 4, finalW, springState.offsetY);

    // 2. Stage canvas render + double-buffered cross-dissolve
    const ctx = this.stageCtx;
    ctx.save();
    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    ctx.clearRect(0, 0, this.width, this.height);
    if (this.nightDim) {
      ctx.filter = "brightness(0.84) saturate(0.92)";
    }

    if (
      this.dissolveProgress < 1 &&
      this.prevBufferCanvas &&
      this.prevBufferCanvas.width > 0
    ) {
      ctx.save();
      ctx.globalAlpha = 1 - this.dissolveProgress;
      ctx.drawImage(
        this.prevBufferCanvas,
        0,
        0,
        this.width,
        this.height,
      );
      ctx.restore();
    }

    ctx.save();
    ctx.globalAlpha = this.dissolveProgress;
    this.drawCurrentAsset(ctx, clipSpec, sample.frameIndex, drawX, drawY, finalW, finalH);
    ctx.restore();

    ctx.restore();

    // 3. Hidden hitCanvas mirror at 1:1 logical pixels for alpha cursor hit-testing
    const hitCtx = this.hitCtx;
    hitCtx.save();
    hitCtx.setTransform(1, 0, 0, 1, 0, 0);
    hitCtx.clearRect(0, 0, this.width, this.height);
    this.drawCurrentAsset(hitCtx, clipSpec, sample.frameIndex, drawX, drawY, finalW, finalH);
    hitCtx.restore();
  }

  private drawContactShadow(
    centerX: number,
    groundY: number,
    spriteW: number,
    liftOffsetY: number,
  ): void {
    const ctx = this.contactCtx;
    if (!ctx) {
      return;
    }
    ctx.save();
    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    ctx.clearRect(0, 0, this.width, this.height);

    const liftFactor = Math.max(0.55, Math.min(1.15, 1 + liftOffsetY / 60));
    const rx = Math.max(24, spriteW * 0.28 * liftFactor);
    const ry = Math.max(7, rx * 0.24);
    const alpha = (this.nightDim ? 0.16 : 0.22) * liftFactor;

    const grad = ctx.createRadialGradient(
      centerX,
      groundY,
      rx * 0.1,
      centerX,
      groundY,
      rx,
    );
    grad.addColorStop(0, `rgba(28, 22, 34, ${alpha.toFixed(3)})`);
    grad.addColorStop(0.65, `rgba(28, 22, 34, ${(alpha * 0.38).toFixed(3)})`);
    grad.addColorStop(1, "rgba(28, 22, 34, 0)");

    ctx.fillStyle = grad;
    ctx.beginPath();
    ctx.ellipse(centerX, groundY, rx, ry, 0, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }

  private drawCurrentAsset(
    ctx: CanvasRenderingContext2D,
    clipSpec: ClipSpec,
    frameIndex: number,
    dx: number,
    dy: number,
    dw: number,
    dh: number,
  ): void {
    if (this.manifest.assetKind === "spritesheet" && clipSpec.spritesheet) {
      const sp = clipSpec.spritesheet;
      const framesPerSheet = sp.cols * sp.rows;
      const clampedFrame = Math.max(0, Math.min(sp.frameCount - 1, frameIndex));
      const sheetIdx = Math.min(
        clipSpec.files.length - 1,
        Math.floor(clampedFrame / framesPerSheet),
      );
      const localIdx = clampedFrame % framesPerSheet;
      const col = localIdx % sp.cols;
      const row = Math.floor(localIdx / sp.cols);
      const relFile = clipSpec.files[sheetIdx];
      const url = joinAssetUrl(this.assetBaseUrl, relFile);
      const bitmap = this.cache.get(url);
      if (bitmap) {
        ctx.drawImage(
          getDrawableSource(bitmap),
          col * sp.frameW,
          row * sp.frameH,
          sp.frameW,
          sp.frameH,
          dx,
          dy,
          dw,
          dh,
        );
        return;
      }
      void this.requestBitmap(url);
    } else if (this.manifest.assetKind === "webm" && clipSpec.files[0]) {
      const url = joinAssetUrl(this.assetBaseUrl, clipSpec.files[0]);
      const video = this.ensureVideo(url, clipSpec.loop);
      if (video && video.readyState >= 2) {
        ctx.drawImage(video, dx, dy, dw, dh);
        return;
      }
    } else if (clipSpec.files[0]) {
      const url = joinAssetUrl(this.assetBaseUrl, clipSpec.files[0]);
      const bitmap = this.cache.get(url);
      if (bitmap) {
        ctx.drawImage(getDrawableSource(bitmap), dx, dy, dw, dh);
        return;
      }
      void this.requestBitmap(url);
    }

    // Fallback to static idle image while spritesheet/video warms up
    const fallbackUrl = joinAssetUrl(this.assetBaseUrl, this.manifest.fallbackIdle);
    const fallbackBitmap = this.cache.get(fallbackUrl);
    if (fallbackBitmap) {
      ctx.drawImage(getDrawableSource(fallbackBitmap), dx, dy, dw, dh);
      return;
    }
    void this.requestBitmap(fallbackUrl);

    // Pure vector fallback silhouette if placeholder image has not finished decoding yet
    ctx.save();
    ctx.fillStyle = "rgba(244, 189, 166, 0.92)";
    ctx.beginPath();
    ctx.arc(dx + dw * 0.5, dy + dh * 0.54, Math.min(dw, dh) * 0.34, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }

  private capturePreviousFrame(): void {
    if (!this.stageCanvas || !this.prevBufferCanvas || !this.prevBufferCtx) {
      return;
    }
    this.prevBufferCtx.save();
    this.prevBufferCtx.setTransform(1, 0, 0, 1, 0, 0);
    this.prevBufferCtx.clearRect(
      0,
      0,
      this.prevBufferCanvas.width,
      this.prevBufferCanvas.height,
    );
    this.prevBufferCtx.drawImage(this.stageCanvas, 0, 0);
    this.prevBufferCtx.restore();
    this.dissolveProgress = 0;
  }

  private prefetchClip(clipId: string): void {
    const spec = this.manifest.clips[clipId];
    if (!spec) {
      return;
    }
    if (this.manifest.assetKind === "webm") {
      if (spec.files[0]) {
        const url = joinAssetUrl(this.assetBaseUrl, spec.files[0]);
        this.ensureVideo(url, spec.loop);
      }
      return;
    }
    for (const rel of spec.files) {
      const url = joinAssetUrl(this.assetBaseUrl, rel);
      void this.requestBitmap(url);
    }
  }

  private async requestBitmap(url: string): Promise<void> {
    if (this.disposed || this.cache.has(url) || this.pendingDecodeKeys.has(url)) {
      return;
    }
    const gen = this.packGeneration;
    this.pendingDecodeKeys.add(url);
    try {
      const bitmap = await this.decodeClient.decode(url);
      if (this.disposed || gen !== this.packGeneration) {
        bitmap.close();
        return;
      }
      this.cache.set(url, bitmap);
    } catch {
      // Silently rely on fallback idle image if a clip asset is missing.
    } finally {
      if (gen === this.packGeneration) {
        this.pendingDecodeKeys.delete(url);
      }
    }
  }

  private ensureVideo(url: string, loop: boolean): HTMLVideoElement | null {
    if (typeof document === "undefined") {
      return null;
    }
    let video = this.videoElements.get(url);
    if (!video) {
      video = document.createElement("video");
      // Must be set before `src` so cross-subdomain `https://asset.localhost` frames never taint hitCanvas.
      video.crossOrigin = "anonymous";
      video.src = url;
      video.muted = true;
      video.playsInline = true;
      video.loop = loop;
      video.preload = "auto";
      this.videoElements.set(url, video);
      // Bound offscreen video elements to keep memory low.
      while (this.videoElements.size > 6) {
        const oldestKey = this.videoElements.keys().next().value;
        if (!oldestKey || oldestKey === url) {
          break;
        }
        const oldVid = this.videoElements.get(oldestKey);
        if (oldVid) {
          oldVid.pause();
          oldVid.removeAttribute("src");
          oldVid.load();
        }
        this.videoElements.delete(oldestKey);
      }
    }
    if (this.activeVideoKey && this.activeVideoKey !== url) {
      const prev = this.videoElements.get(this.activeVideoKey);
      prev?.pause();
    }
    this.activeVideoKey = url;
    if (!this.paused && video.paused) {
      void video.play().catch(() => {
        // Ignore playback errors in headless environments.
      });
    }
    return video;
  }

  private clearVideos(): void {
    for (const video of this.videoElements.values()) {
      video.pause();
      video.removeAttribute("src");
      video.load();
    }
    this.videoElements.clear();
    this.activeVideoKey = null;
  }
}
