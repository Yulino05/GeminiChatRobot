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
import { PetFxLayer } from "./fx_layer";
import { BreathingBlinkController, SpringDamper2D } from "./physics";
import { collectContextualAmbientClips } from "./activity_catalog";
import {
  PetActionStateMachine,
  pickGentleStrokeClip,
  resolveClipForState,
} from "./state_machine";

export const HIT_ALPHA_THRESHOLD = 16;
const CROSS_DISSOLVE_SECONDS = 0.052;
const LAND_DROP_DURATION_SEC = 0.135;
const IDLE_FRAME_INTERVAL_MS = 34; // ~29fps when calm/resting to save GPU
const AMBIENT_MIN_INTERVAL_SEC = 85;
const AMBIENT_MAX_INTERVAL_SEC = 150;
const AMBIENT_HISTORY_MAX = 8;
const AFFECT_ONESHOT_COOLDOWN_MS = 45_000;
const MAX_VIDEO_CACHE_ENTRIES = 16;
const WARMUP_WEBM_CLIPS = ["idle", "drag", "click_wave", "click_happy", "move_step"] as const;
const SIDE_PEEK_REL_PATH = "sprites/side_peek.webp";
const SIDE_PEEK_COLS = 8;
const SIDE_PEEK_ROWS = 8;
const SIDE_PEEK_FPS = 12;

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
  private fxCanvas: HTMLCanvasElement | null = null;
  private fxCtx: CanvasRenderingContext2D | null = null;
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
  private readonly fx = new PetFxLayer();

  private snapshot: DesktopStateSnapshot | null = null;
  private docked = false;
  private dockSide: EdgeDockSide = "right";
  private dragging = false;
  private dragLiftBlend = 0;
  private landingAnim: { elapsed: number; duration: number; startLift: number } | null = null;
  private hoverActive = false;
  private hoverNormX = 0.5;
  private strolling = false;
  private facingLeft = false;
  private paused = false;
  private nightDim = false;
  private disposed = false;

  private rafId: number | null = null;
  private lastTickMs = 0;
  private lastRenderMs = 0;
  private smoothedFps = 0;
  private dissolveProgress = 1;
  private presentedClipId = "";
  private packGeneration = 0;
  private ambientCountdownSec = 95;
  private recentAmbientClips: string[] = [];
  private lastAppliedAffectKey = "";
  private lastAppliedWakeFlag = false;
  private lastAppliedGlint = "none";
  private lastAffectAnimAtMs = -Infinity;
  private lastStrokeClipId = "";
  private thinkingAlternator = false;
  private lastInteractionAtMs = Date.now();
  private lastFeedAtMs = Date.now();
  private onAmbientClipHandler: ((clipId: string) => void) | null = null;
  private dragSparkleCooldown = 0;
  private pendingDecodeKeys = new Set<string>();
  private videoElements = new Map<string, HTMLVideoElement>();
  private activeVideoKey: string | null = null;
  private sidePeekBitmap: CloseableBitmap | null = null;
  private sidePeekElapsedSec = 0;
  private dockPeekBlend = 0;
  private dockHoverHoldSec = 0;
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
    this.fxCanvas = options.fxCanvas ?? null;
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
    if (this.fxCanvas) {
      this.configureCanvas(this.fxCanvas, this.width, this.height, this.dpr);
      this.fxCtx = this.fxCanvas.getContext("2d");
    }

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
    this.clearSidePeekBitmap();

    this.manifest = bundle.manifest;
    this.assetBaseUrl = bundle.asset_base_url || "./assets";
    this.audioPlayer.configureFromManifest(this.manifest, this.assetBaseUrl);

    const decision = resolveClipForState(this.manifest, this.snapshot, {
      docked: this.docked,
      dragging: this.dragging,
    });
    this.stateMachine.setManifest(this.manifest, decision.clipId);
    this.presentedClipId = decision.clipId;
    this.dissolveProgress = 1;
    this.lastAppliedAffectKey = "";
    this.lastAppliedWakeFlag = false;
    this.lastAppliedGlint = "none";
    this.resetAmbientTimer();

    // Preload fallback idle bitmap so frame 0 renders immediately without flicker.
    const fallbackUrl = joinAssetUrl(this.assetBaseUrl, this.manifest.fallbackIdle);
    void this.requestBitmap(fallbackUrl);
    if (!bundle.is_fallback_static) {
      void this.probeOptionalSidePeek();
    }
    this.prefetchClip(decision.clipId);
    if (this.manifest.assetKind === "webm") {
      for (const warmClipId of WARMUP_WEBM_CLIPS) {
        if (warmClipId !== decision.clipId && this.manifest.clips[warmClipId]) {
          this.prefetchClip(warmClipId);
        }
      }
    }
  }

  applySnapshot(snapshot: DesktopStateSnapshot): void {
    this.snapshot = snapshot;
    const isSleeping =
      snapshot.activity_mode === "休眠" || snapshot.micro_state.is_sleeping;
    this.audioPlayer.setGateState({ isSleeping });

    // Calm base clip MUST only come from sleep / edge_peek / activity_mode (never an affect_flavor action),
    // so long-lived emotions (20+ min) stay calm in `idle` instead of looping excited/shy clips forever.
    const calmBaseClip = this.resolveCalmBaseClip(snapshot);
    this.stateMachine.setBaseClip(calmBaseClip);

    const decision = resolveClipForState(this.manifest, snapshot, {
      docked: this.docked,
      dragging: this.dragging,
    });

    const activeAffect = snapshot.affect?.active_items?.[0];
    const currentAffectKey =
      decision.reason === "affect_flavor"
        ? `${activeAffect?.flavor_id ?? snapshot.micro_state?.mood_flavor ?? ""}:${(activeAffect?.stage ?? "active").toLowerCase()}`
        : "";
    const currentGlint = snapshot.background_glint ?? "none";
    const currentWake = Boolean(snapshot.wake_state?.awake_recently);

    if (
      decision.reason === "sleep_override" ||
      decision.reason === "edge_peek" ||
      decision.reason === "drag"
    ) {
      const sample = this.stateMachine.transitionTo(decision.clipId, {
        oneShot: false,
      });
      if (sample.clipChanged) {
        this.prefetchClip(sample.activeClipId);
      }
    } else if (decision.reason === "background_glint") {
      if (currentGlint !== this.lastAppliedGlint) {
        let targetClip = decision.clipId;
        if (
          currentGlint === "thinking" &&
          this.manifest.clips.txt_deep_think
        ) {
          this.thinkingAlternator = !this.thinkingAlternator;
          targetClip = this.thinkingAlternator ? "txt_deep_think" : decision.clipId;
        }
        const sample = this.stateMachine.transitionTo(targetClip, {
          oneShot: decision.oneShot,
        });
        if (sample.clipChanged) {
          this.prefetchClip(sample.activeClipId);
        }
      }
    } else if (decision.reason === "affect_flavor") {
      const nowMs = Date.now();
      const affectChanged =
        Boolean(currentAffectKey) && currentAffectKey !== this.lastAppliedAffectKey;
      const cooldownOk = nowMs - this.lastAffectAnimAtMs >= AFFECT_ONESHOT_COOLDOWN_MS;
      if (affectChanged && cooldownOk && !this.dragging && !this.strolling) {
        this.lastAffectAnimAtMs = nowMs;
        const sample = this.stateMachine.transitionTo(decision.clipId, {
          oneShot: true,
        });
        if (sample.clipChanged) {
          this.prefetchClip(sample.activeClipId);
        }
      }
    } else if (decision.reason === "awake_recently") {
      if (currentWake && !this.lastAppliedWakeFlag && !this.dragging) {
        const sample = this.stateMachine.transitionTo(decision.clipId, {
          oneShot: true,
        });
        if (sample.clipChanged) {
          this.prefetchClip(sample.activeClipId);
        }
      }
    } else if (!this.dragging && !this.strolling) {
      // Pure activity_mode change: settle smoothly to calm base clip without interrupting active one-shots.
      const currentState = this.stateMachine.getState();
      if (currentState.activeClipId !== calmBaseClip && currentState.stage === "loop") {
        const sample = this.stateMachine.transitionTo(calmBaseClip, {
          oneShot: false,
        });
        if (sample.clipChanged) {
          this.prefetchClip(sample.activeClipId);
        }
      }
    }

    this.lastAppliedAffectKey = currentAffectKey;
    this.lastAppliedWakeFlag = currentWake;
    this.lastAppliedGlint = currentGlint;
  }

  private resolveCalmBaseClip(snapshot: DesktopStateSnapshot): string {
    if (
      snapshot.activity_mode === "休眠" ||
      snapshot.micro_state?.is_sleeping === true
    ) {
      return this.manifest.clips.act_nap ? "act_nap" : "idle";
    }
    if (this.docked) {
      const peek = this.manifest.stateMapping.edge_peek.peek;
      return peek && this.manifest.clips[peek] ? peek : "idle";
    }
    type ActivityKey = keyof AssetPackManifest["stateMapping"]["activity_mode"];
    const rawMode = snapshot.activity_mode;
    const mode: ActivityKey =
      rawMode === "摸鱼" || rawMode === "犯困" || rawMode === "休眠"
        ? rawMode
        : "活跃";
    const primary = this.manifest.stateMapping.activity_mode[mode]?.primary;
    return primary && this.manifest.clips[primary] ? primary : "idle";
  }

  triggerClip(clipId: string, options: TriggerClipOptions = {}): void {
    const sample = this.stateMachine.transitionTo(clipId, options);
    if (sample.clipChanged) {
      this.prefetchClip(sample.activeClipId);
    }
  }

  triggerFeed(foodName?: string, actionHint?: string): void {
    const now = Date.now();
    this.lastInteractionAtMs = now;
    this.lastFeedAtMs = now;
    const decision = resolveClipForState(this.manifest, this.snapshot, {
      foodName,
      foodActionHint: actionHint,
    });
    this.triggerClip(decision.clipId, {
      immediate: true,
      oneShot: decision.oneShot,
    });
    this.spring.impulse(0, -90, 0.9);
    this.spring.tiltImpulse((Math.random() > 0.5 ? 1 : -1) * 55);
    const fxPos = this.getZoneFxPoint("cheek");
    this.fx.spawnFeedBurst(fxPos.x, fxPos.y);
    this.resetAmbientTimer();
    if (decision.sound) {
      this.audioPlayer.play(decision.sound);
    }
  }

  triggerTouch(zone: TouchZone, gesture: TouchGesture): void {
    this.lastInteractionAtMs = Date.now();
    const decision = resolveClipForState(this.manifest, this.snapshot, {
      touchZone: zone,
      touchGesture: gesture,
    });
    const isSidePeekDocked = this.docked && this.sidePeekBitmap !== null;
    if (gesture === "stroke") {
      if (!isSidePeekDocked) {
        const strokeClip = pickGentleStrokeClip(
          this.manifest,
          this.lastStrokeClipId,
        );
        this.lastStrokeClipId = strokeClip;
        this.triggerClip(strokeClip, {
          immediate: true,
          oneShot: true,
        });
      }
    } else if (!isSidePeekDocked) {
      this.triggerClip(decision.clipId, {
        immediate: true,
        oneShot: decision.oneShot,
      });
    }
    const impulseY = zone === "head" ? 75 : zone === "cheek" ? -45 : 50;
    const impulseX = gesture === "stroke" ? (isSidePeekDocked ? 34 : 70) : 0;
    this.spring.impulse(impulseX, impulseY, zone === "head" ? 1.15 : 0.78);
    const tiltKick =
      gesture === "stroke"
        ? (this.hoverNormX >= 0.5 ? 1 : -1) * (isSidePeekDocked ? 28 : 52)
        : (this.hoverNormX >= 0.5 ? -1 : 1) * (gesture === "double_tap" ? 95 : 64);
    this.spring.tiltImpulse(tiltKick);
    const fxPos = this.getZoneFxPoint(zone);
    if (gesture === "stroke") {
      this.fx.spawnStrokeBurst(fxPos.x, fxPos.y);
    } else {
      this.fx.spawnTapBurst(fxPos.x, fxPos.y, gesture === "double_tap");
    }
    this.resetAmbientTimer();
    if (decision.sound) {
      this.audioPlayer.play(decision.sound);
    }
  }

  triggerDrag(active: boolean, deltaX = 0, deltaY = 0): void {
    if (active) {
      this.lastInteractionAtMs = Date.now();
    }
    const wasDragging = this.dragging;
    this.dragging = active;
    if (active) {
      this.landingAnim = null;
      this.spring.setTarget(
        Math.max(-22, Math.min(22, -deltaX * 0.42)),
        Math.max(-16, Math.min(16, deltaY * 0.22)),
      );
      this.spring.setTiltTarget(Math.max(-22, Math.min(22, deltaX * 1.15)));
      const speed = Math.hypot(deltaX, deltaY);
      if (speed >= 8 && this.dragSparkleCooldown <= 0) {
        const pt = this.getZoneFxPoint("body");
        this.fx.spawnDragSparkle(pt.x, pt.y, deltaX, deltaY);
        this.dragSparkleCooldown = 0.06;
      }
      if (!wasDragging) {
        this.spring.impulse(0, -45, -0.75);
        const decision = resolveClipForState(this.manifest, this.snapshot, {
          dragging: true,
        });
        this.triggerClip(decision.clipId, { immediate: true });
      }
      this.resetAmbientTimer();
    } else {
      this.spring.setTarget(0, 0);
      this.spring.setTiltTarget(0);
      if (wasDragging) {
        this.landingAnim = {
          elapsed: 0,
          duration: LAND_DROP_DURATION_SEC,
          startLift: Math.max(0.35, this.dragLiftBlend),
        };
        const decision = resolveClipForState(this.manifest, this.snapshot, {
          docked: this.docked,
          dragging: false,
        });
        this.triggerClip(decision.clipId, { immediate: false });
      }
    }
  }

  setHoverFocus(normX: number, _normY: number, active: boolean): void {
    const wasActive = this.hoverActive;
    this.hoverActive = active;
    if (active && Number.isFinite(normX)) {
      this.hoverNormX = Math.max(0, Math.min(1, normX));
      if (this.docked) {
        this.dockHoverHoldSec = 0.22;
      }
      if (!this.dragging && !this.docked) {
        const lean = (this.hoverNormX - 0.5) * 8.4; // subtle +-4.2 deg head lean toward cursor
        this.spring.setTiltTarget(lean);
      }
    } else {
      if (wasActive && this.docked) {
        this.dockHoverHoldSec = 0.22;
      }
      if (!this.dragging) {
        this.spring.setTiltTarget(0);
      }
    }
  }

  setStrollState(
    active: boolean,
    facingLeft: boolean,
    bouncedSide: "left" | "right" | "top" | "bottom" | null = null,
  ): void {
    const wasStrolling = this.strolling;
    this.strolling = active;
    if (active) {
      this.facingLeft = facingLeft;
      if (bouncedSide) {
        const bounceX =
          bouncedSide === "left" ? 85 : bouncedSide === "right" ? -85 : 0;
        const bounceY =
          bouncedSide === "top" ? 55 : bouncedSide === "bottom" ? -55 : -24;
        this.spring.impulse(bounceX, bounceY, 0.85);
        const turnClip = this.manifest.clips.turn ? "turn" : "move_step";
        this.triggerClip(turnClip, { immediate: true, oneShot: turnClip === "turn" });
      } else if (!wasStrolling) {
        // ~20% chance to sprint with `move_run` on autonomous stroll start (gracefully falls back).
        const useRun =
          Boolean(this.manifest.clips.move_run) && Math.random() < 0.2;
        const walkClip = useRun
          ? "move_run"
          : this.manifest.clips.move_step
            ? "move_step"
            : "idle";
        this.triggerClip(walkClip, { immediate: false });
      }
      this.resetAmbientTimer();
    } else if (wasStrolling) {
      this.facingLeft = false;
      const decision = resolveClipForState(this.manifest, this.snapshot, {
        docked: this.docked,
        dragging: this.dragging,
      });
      this.triggerClip(decision.clipId, { immediate: false });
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

  getLoadedManifest(): AssetPackManifest {
    return this.manifest;
  }

  noteInteraction(): void {
    this.lastInteractionAtMs = Date.now();
  }

  setOnAmbientClip(handler: ((clipId: string) => void) | null): void {
    this.onAmbientClipHandler = handler;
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

  /** Returns the visual Y coordinate of the character's head top so bubbles anchor cleanly right above the ears. */
  getHeadAnchorY(): number {
    if (this.lastDrawRect && this.lastDrawRect.h > 20) {
      return Math.max(24, Math.round(this.lastDrawRect.y + this.lastDrawRect.h * 0.08));
    }
    return Math.max(24, this.paddingTop + 14);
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
    this.clearSidePeekBitmap();
    this.fx.clear();
    if (this.ownsDecodeClient) {
      this.decodeClient.dispose();
    }
    this.stageCtx = null;
    this.contactCtx = null;
    this.hitCtx = null;
    this.fxCtx = null;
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
      const dockPeekActive = this.hoverActive || this.dockHoverHoldSec > 0;
      const dockAnimating =
        this.docked &&
        (this.dockHoverHoldSec > 0 ||
          (dockPeekActive && this.dockPeekBlend < 0.99) ||
          (!dockPeekActive && this.dockPeekBlend > 0.01));
      const needsHighFps =
        this.dragging ||
        this.strolling ||
        this.landingAnim !== null ||
        this.hoverActive ||
        dockAnimating ||
        this.dissolveProgress < 1 ||
        this.fx.hasActiveEffects() ||
        !this.spring.isSettled();

      if (
        !needsHighFps &&
        this.lastRenderMs > 0 &&
        nowMs - this.lastRenderMs < IDLE_FRAME_INTERVAL_MS
      ) {
        this.rafId = requestAnimationFrame(tick);
        return;
      }

      const dtSec =
        this.lastTickMs > 0 ? Math.min(0.1, (nowMs - this.lastTickMs) / 1000) : 1 / 60;
      this.lastTickMs = nowMs;
      this.lastRenderMs = nowMs;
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
    const desiredClipId = sample.activeClipId;
    if (!this.presentedClipId || !this.manifest.clips[this.presentedClipId]) {
      this.presentedClipId = desiredClipId;
    }

    // Wait-until-ready clip switch: keep rendering the currently ready clip while the next clip
    // decodes in the background so webm/spritesheet transitions never flash fallbackIdle or pop scale.
    if (desiredClipId !== this.presentedClipId) {
      if (this.isClipAssetReady(desiredClipId, sample.frameIndex)) {
        this.capturePreviousFrame();
        this.presentedClipId = desiredClipId;
      } else {
        this.prefetchClip(desiredClipId);
        // If current presented clip isn't ready either (cold boot), allow desired clip to take over.
        if (!this.isClipAssetReady(this.presentedClipId, sample.frameIndex)) {
          this.presentedClipId = desiredClipId;
        }
      }
    }

    if (this.dragSparkleCooldown > 0) {
      this.dragSparkleCooldown = Math.max(0, this.dragSparkleCooldown - dtSec);
    }

    // Smoothly blend scruff-hang lift while dragging, or run 2-phase landing drop + mochi impact.
    if (this.dragging) {
      this.dragLiftBlend = Math.min(1, this.dragLiftBlend + dtSec * 12);
    } else if (this.landingAnim) {
      this.landingAnim.elapsed += dtSec;
      const p = Math.min(1, this.landingAnim.elapsed / this.landingAnim.duration);
      this.dragLiftBlend = this.landingAnim.startLift * (1 - p * p);
      if (p >= 1) {
        this.landingAnim = null;
        this.dragLiftBlend = 0;
        this.spring.impulse(0, 155, 1.65);
        const footX = this.width * 0.5;
        const footY = this.height - this.paddingBottom;
        this.fx.spawnLandingImpact(footX, footY);
        const landSound = this.manifest.stateMapping.touch.landSound ?? "land";
        this.audioPlayer.play(landSound);
      }
    } else if (this.dragLiftBlend > 0) {
      this.dragLiftBlend = Math.max(0, this.dragLiftBlend - dtSec * 10);
    }

    this.maybeTriggerAmbientAction(dtSec);

    if (this.dissolveProgress < 1) {
      this.dissolveProgress = Math.min(
        1,
        this.dissolveProgress + dtSec / CROSS_DISSOLVE_SECONDS,
      );
    }

    const isSleeping =
      this.snapshot?.activity_mode === "休眠" ||
      this.snapshot?.micro_state?.is_sleeping === true;

    const springState = this.spring.update(dtSec);
    const breathState = this.breathing.update(dtSec, {
      isSleeping,
      energyBand: this.snapshot?.micro_state?.energy_band,
    });

    const clipSpec =
      this.manifest.clips[this.presentedClipId] ??
      this.manifest.clips[desiredClipId] ??
      this.manifest.clips.idle;

    const useSidePeekSheet =
      this.docked && !this.dragging && this.sidePeekBitmap !== null;
    if (useSidePeekSheet) {
      this.sidePeekElapsedSec += dtSec;
    } else {
      this.sidePeekElapsedSec = 0;
    }

    // Smoothly interpolate hover peek-out offset with 220ms exit hysteresis when clinging to an edge.
    if (this.docked && !this.dragging) {
      if (this.hoverActive) {
        this.dockHoverHoldSec = 0.22;
      } else if (this.dockHoverHoldSec > 0) {
        this.dockHoverHoldSec = Math.max(0, this.dockHoverHoldSec - dtSec);
      }
      const targetPeek = this.hoverActive || this.dockHoverHoldSec > 0 ? 1 : 0;
      const step = Math.min(1, dtSec * 10);
      this.dockPeekBlend += (targetPeek - this.dockPeekBlend) * step;
      if (Math.abs(targetPeek - this.dockPeekBlend) < 0.005) {
        this.dockPeekBlend = targetPeek;
      }
    } else {
      this.dockPeekBlend = 0;
      this.dockHoverHoldSec = 0;
    }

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

    // Locally baked `side_peek.webp` is pre-normalized to match `idle` height & foot baseline at scale 1.0,
    // with the character's cling edge aligned flush at x=0 (left edge) for crisp bezel docking.
    const scale = useSidePeekSheet ? 1.0 : clipSpec.renderScale;
    const blinkDip = 1 - breathState.blinkWeight * 0.012;
    const finalW = drawW * scale * springState.scaleX;
    const finalH =
      drawH * scale * springState.scaleY * breathState.breathScaleY * blinkDip;
    const fallbackDockShiftMag = Math.max(
      0,
      this.width * 0.5 - finalW * 0.24 - 22 * this.dockPeekBlend,
    );
    const liftOffsetY = -12 * this.dragLiftBlend;
    let centerX: number;
    if (useSidePeekSheet) {
      const sheetPeekInward = 6 * this.dockPeekBlend;
      const alignedDrawX =
        this.dockSide === "right"
          ? this.width - finalW - sheetPeekInward
          : sheetPeekInward;
      centerX = alignedDrawX + finalW * 0.5 + springState.offsetX;
    } else {
      const dockShiftX =
        this.docked && !this.dragging
          ? this.dockSide === "right"
            ? fallbackDockShiftMag
            : -fallbackDockShiftMag
          : 0;
      centerX =
        this.width * 0.5 +
        springState.offsetX +
        (this.docked ? 0 : breathState.breathOffsetX) +
        dockShiftX;
    }
    const footY =
      this.height -
      this.paddingBottom +
      (useSidePeekSheet ? 0 : clipSpec.renderOffsetY) +
      springState.offsetY +
      breathState.breathOffsetY +
      liftOffsetY;
    const drawX = centerX - finalW * 0.5;
    const drawY = footY - finalH;
    this.lastDrawRect = { x: drawX, y: drawY, w: finalW, h: finalH };

    // Dynamic rotation pivot: anchored at feet (0.90) normally, shifts to scruff (0.24) when dragged.
    const pivotNormY = 0.9 - 0.66 * this.dragLiftBlend;
    const pivotX = centerX;
    const pivotY = drawY + finalH * pivotNormY;
    const sleepTiltDeg = isSleeping ? Math.sin(breathState.breathWave * 1.4) * 1.47 : 0;
    const dockPeekTiltDeg =
      this.docked && !this.dragging && !useSidePeekSheet
        ? (this.dockSide === "right" ? -1 : 1) * (3.5 + 3.0 * this.dockPeekBlend)
        : 0;
    const tiltRad =
      ((useSidePeekSheet
        ? 0
        : this.docked && !this.dragging
          ? dockPeekTiltDeg + springState.tiltDeg * 0.35
          : springState.tiltDeg + sleepTiltDeg) *
        Math.PI) /
      180;
    const mirrorHorizontal = useSidePeekSheet
      ? this.dockSide === "right"
      : this.docked && !this.dragging
        ? this.dockSide === "left"
        : this.facingLeft;

    // 1. Dedicated bottom contact shadow layer (contactCanvas — hidden when side-docked)
    this.drawContactShadow(
      centerX,
      this.height - this.paddingBottom + 4,
      finalW,
      springState.offsetY + liftOffsetY,
    );

    // 2. Stage canvas render + crisp plus-lighter cross-dissolve
    const ctx = this.stageCtx;
    ctx.save();
    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    ctx.clearRect(0, 0, this.width, this.height);
    if (this.nightDim) {
      ctx.filter = "brightness(0.84) saturate(0.92)";
    }

    const blending =
      !useSidePeekSheet &&
      this.dissolveProgress < 1 &&
      this.prevBufferCanvas !== null &&
      this.prevBufferCanvas.width > 0;
    if (blending && this.prevBufferCanvas) {
      ctx.save();
      ctx.globalAlpha = 1 - this.dissolveProgress;
      ctx.drawImage(this.prevBufferCanvas, 0, 0, this.width, this.height);
      ctx.restore();
    }

    ctx.save();
    if (blending) {
      ctx.globalCompositeOperation = "lighter";
      ctx.globalAlpha = this.dissolveProgress;
    }
    if (Math.abs(tiltRad) > 0.0005) {
      ctx.translate(pivotX, pivotY);
      ctx.rotate(tiltRad);
      ctx.translate(-pivotX, -pivotY);
    }
    if (mirrorHorizontal) {
      ctx.translate(centerX, 0);
      ctx.scale(-1, 1);
      ctx.translate(-centerX, 0);
    }
    if (useSidePeekSheet) {
      this.drawSidePeekFrame(ctx, drawX, drawY, finalW, finalH);
    } else {
      this.drawCurrentAsset(ctx, clipSpec, sample.frameIndex, drawX, drawY, finalW, finalH);
    }
    ctx.restore();

    ctx.restore();

    // 3. Hidden hitCanvas mirror at 1:1 logical pixels for alpha cursor hit-testing
    const hitCtx = this.hitCtx;
    hitCtx.save();
    hitCtx.setTransform(1, 0, 0, 1, 0, 0);
    hitCtx.clearRect(0, 0, this.width, this.height);
    if (Math.abs(tiltRad) > 0.0005) {
      hitCtx.translate(pivotX, pivotY);
      hitCtx.rotate(tiltRad);
      hitCtx.translate(-pivotX, -pivotY);
    }
    if (mirrorHorizontal) {
      hitCtx.translate(centerX, 0);
      hitCtx.scale(-1, 1);
      hitCtx.translate(-centerX, 0);
    }
    if (useSidePeekSheet) {
      this.drawSidePeekFrame(hitCtx, drawX, drawY, finalW, finalH);
    } else {
      this.drawCurrentAsset(hitCtx, clipSpec, sample.frameIndex, drawX, drawY, finalW, finalH);
    }
    hitCtx.restore();

    // 4. Front FX layer (particles, shockwaves, floating popups, sleep bubble)
    const sleepOriginX = centerX + finalW * 0.14;
    const sleepOriginY = drawY + finalH * 0.34;
    this.fx.update(dtSec, {
      isSleeping,
      sleepOriginX,
      sleepOriginY,
    });
    if (this.fxCtx) {
      this.fx.render(
        this.fxCtx,
        this.width,
        this.height,
        this.dpr,
        isSleeping
          ? {
              x: sleepOriginX,
              y: sleepOriginY,
              breathWave: breathState.breathWave,
            }
          : null,
      );
    }
  }

  private getZoneFxPoint(zone: TouchZone): { x: number; y: number } {
    if (this.lastDrawRect) {
      const r = this.lastDrawRect;
      const yFactor = zone === "head" ? 0.24 : zone === "cheek" ? 0.44 : 0.64;
      return { x: r.x + r.w * 0.5, y: r.y + r.h * yFactor };
    }
    const yFactor = zone === "head" ? 0.32 : zone === "cheek" ? 0.48 : 0.65;
    return { x: this.width * 0.5, y: this.height * yFactor };
  }

  private resetAmbientTimer(): void {
    this.ambientCountdownSec =
      AMBIENT_MIN_INTERVAL_SEC +
      Math.random() * (AMBIENT_MAX_INTERVAL_SEC - AMBIENT_MIN_INTERVAL_SEC);
  }

  private maybeTriggerAmbientAction(dtSec: number): void {
    if (
      this.dragging ||
      this.docked ||
      this.paused ||
      this.snapshot?.activity_mode === "休眠" ||
      this.snapshot?.micro_state?.is_sleeping === true
    ) {
      return;
    }
    this.ambientCountdownSec -= dtSec;
    if (this.ambientCountdownSec > 0) {
      return;
    }
    this.resetAmbientTimer();

    type ActivityKey = keyof AssetPackManifest["stateMapping"]["activity_mode"];
    const rawMode = this.snapshot?.activity_mode;
    const mode: ActivityKey =
      rawMode === "摸鱼" || rawMode === "犯困" || rawMode === "休眠"
        ? rawMode
        : "活跃";
    const entry = this.manifest.stateMapping.activity_mode[mode];
    const baseFallbacks = (entry?.fallbacks ?? []).filter((id: string) =>
      Boolean(this.manifest.clips[id]),
    );
    const now = new Date();
    const nowMs = now.getTime();
    const contextual = collectContextualAmbientClips({
      manifest: this.manifest,
      snapshot: this.snapshot,
      now,
      idleWithoutInteractionSec: Math.max(0, (nowMs - this.lastInteractionAtMs) / 1000),
      idleWithoutFeedSec: Math.max(0, (nowMs - this.lastFeedAtMs) / 1000),
    });

    // Prefer contextual life/holiday/season clips gently (~45% when available) while keeping
    // the exact restrained 85-150s ambient cadence.
    const freshContextual = contextual.filter(
      (id) => !this.recentAmbientClips.includes(id),
    );
    const freshBase = baseFallbacks.filter(
      (id) => !this.recentAmbientClips.includes(id),
    );

    let pool: string[];
    if (freshContextual.length > 0 && (freshBase.length === 0 || Math.random() < 0.48)) {
      pool = freshContextual;
    } else if (freshBase.length > 0) {
      pool = freshBase;
    } else if (contextual.length > 0) {
      pool = contextual;
    } else {
      pool = baseFallbacks;
    }
    if (pool.length === 0) {
      return;
    }
    const chosen = pool[Math.floor(Math.random() * pool.length)];
    if (!chosen) {
      return;
    }
    this.recentAmbientClips.push(chosen);
    if (this.recentAmbientClips.length > AMBIENT_HISTORY_MAX) {
      this.recentAmbientClips.shift();
    }
    this.triggerClip(chosen, { immediate: false, oneShot: true });
    this.onAmbientClipHandler?.(chosen);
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
    if (this.docked) {
      // No ground shadow when clinging to the side bezel.
      ctx.restore();
      return;
    }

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
      const video = this.ensureVideo(url, clipSpec.loop, true);
      if (video && video.readyState >= 2) {
        ctx.drawImage(video, dx, dy, dw, dh);
        return;
      }
      // Keep last ready video frame during decode hiccups instead of flashing stretched idle.png.
      if (this.activeVideoKey && this.activeVideoKey !== url) {
        const prevVid = this.videoElements.get(this.activeVideoKey);
        if (prevVid && prevVid.readyState >= 2) {
          ctx.drawImage(prevVid, dx, dy, dw, dh);
          return;
        }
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

    // Cold-boot fallback to static idle image: ALWAYS preserve natural aspect ratio & foot alignment
    // so a 1:1 idle.png is never stretched wide into a 16:9 video box.
    const fallbackUrl = joinAssetUrl(this.assetBaseUrl, this.manifest.fallbackIdle);
    const fallbackBitmap = this.cache.get(fallbackUrl);
    if (fallbackBitmap) {
      const natW = Math.max(1, fallbackBitmap.width || dh);
      const natH = Math.max(1, fallbackBitmap.height || dh);
      const fbAspect = natW / natH;
      let fbH = dh;
      let fbW = fbH * fbAspect;
      if (fbW > dw) {
        fbW = dw;
        fbH = fbW / fbAspect;
      }
      const fbX = dx + (dw - fbW) * 0.5;
      const fbY = dy + (dh - fbH);
      ctx.drawImage(getDrawableSource(fallbackBitmap), fbX, fbY, fbW, fbH);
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

  private isClipAssetReady(clipId: string, frameIndex: number): boolean {
    const spec = this.manifest.clips[clipId];
    if (!spec || !spec.files[0]) {
      return true;
    }
    if (this.manifest.assetKind === "webm") {
      const url = joinAssetUrl(this.assetBaseUrl, spec.files[0]);
      const video = this.videoElements.get(url);
      return Boolean(video && video.readyState >= 2);
    }
    if (this.manifest.assetKind === "spritesheet" && spec.spritesheet) {
      const sp = spec.spritesheet;
      const framesPerSheet = sp.cols * sp.rows;
      const clampedFrame = Math.max(0, Math.min(sp.frameCount - 1, frameIndex));
      const sheetIdx = Math.min(
        spec.files.length - 1,
        Math.floor(clampedFrame / framesPerSheet),
      );
      const url = joinAssetUrl(this.assetBaseUrl, spec.files[sheetIdx]);
      return this.cache.has(url);
    }
    const url = joinAssetUrl(this.assetBaseUrl, spec.files[0]);
    return this.cache.has(url);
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
        this.ensureVideo(url, spec.loop, false);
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

  private ensureVideo(
    url: string,
    loop: boolean,
    activate: boolean,
  ): HTMLVideoElement | null {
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
      // True LRU eviction with generous pool so frequent clips never re-decode on main thread.
      const idleRel = this.manifest.clips.idle?.files[0];
      const pinnedIdleUrl = idleRel ? joinAssetUrl(this.assetBaseUrl, idleRel) : null;
      while (this.videoElements.size > MAX_VIDEO_CACHE_ENTRIES) {
        let evictKey: string | null = null;
        for (const key of this.videoElements.keys()) {
          if (key !== url && key !== this.activeVideoKey && key !== pinnedIdleUrl) {
            evictKey = key;
            break;
          }
        }
        if (!evictKey) {
          break;
        }
        const oldVid = this.videoElements.get(evictKey);
        if (oldVid) {
          oldVid.pause();
          oldVid.removeAttribute("src");
          oldVid.load();
        }
        this.videoElements.delete(evictKey);
      }
    } else {
      // Refresh LRU recency
      this.videoElements.delete(url);
      this.videoElements.set(url, video);
    }

    video.loop = loop;
    if (!activate) {
      // Warm up decoding in background without pausing the currently playing clip.
      if (video.readyState < 2 && typeof video.load === "function" && video.networkState === 0) {
        video.load();
      }
      return video;
    }

    if (this.activeVideoKey && this.activeVideoKey !== url) {
      const prev = this.videoElements.get(this.activeVideoKey);
      prev?.pause();
    }
    const switched = this.activeVideoKey !== url;
    this.activeVideoKey = url;
    if (!this.paused && (video.ended || (switched && !loop))) {
      try {
        video.currentTime = 0;
      } catch {
        // Ignore seek errors while metadata is still loading.
      }
    }
    if (!this.paused && video.paused) {
      void video.play().catch(() => {
        // Ignore playback errors in headless environments.
      });
    }
    return video;
  }

  private drawSidePeekFrame(
    ctx: CanvasRenderingContext2D,
    dx: number,
    dy: number,
    dw: number,
    dh: number,
  ): void {
    const bmp = this.sidePeekBitmap;
    if (!bmp) {
      return;
    }
    // 8x8 = 64 frames: 0..23 tucked cling/blink, 24..47 hover peek-out (with 220ms exit hysteresis).
    const segStart = this.hoverActive || this.dockHoverHoldSec > 0 ? 24 : 0;
    const segLen = 24;
    const frameIdx =
      segStart + (Math.floor(this.sidePeekElapsedSec * SIDE_PEEK_FPS) % segLen);
    const col = frameIdx % SIDE_PEEK_COLS;
    const row = Math.floor(frameIdx / SIDE_PEEK_COLS) % SIDE_PEEK_ROWS;
    const cellW = Math.max(1, Math.floor(bmp.width / SIDE_PEEK_COLS));
    const cellH = Math.max(1, Math.floor(bmp.height / SIDE_PEEK_ROWS));
    ctx.drawImage(
      getDrawableSource(bmp),
      col * cellW,
      row * cellH,
      cellW,
      cellH,
      dx,
      dy,
      dw,
      dh,
    );
  }

  private async probeOptionalSidePeek(): Promise<void> {
    if (this.disposed) {
      return;
    }
    const gen = this.packGeneration;
    const url = joinAssetUrl(this.assetBaseUrl, SIDE_PEEK_REL_PATH);
    try {
      const bitmap = await this.decodeClient.decode(url);
      if (this.disposed || gen !== this.packGeneration) {
        bitmap.close();
        return;
      }
      this.clearSidePeekBitmap();
      this.sidePeekBitmap = bitmap;
    } catch {
      // Optional side-peek sheet absent -> cleanly falls back to whisper_screen.
    }
  }

  private clearSidePeekBitmap(): void {
    if (this.sidePeekBitmap) {
      try {
        this.sidePeekBitmap.close();
      } catch {
        // Ignore already-closed bitmap.
      }
      this.sidePeekBitmap = null;
    }
    this.sidePeekElapsedSec = 0;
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
