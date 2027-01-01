import type {
  ActivityMode,
  AffectFlavorId,
  AssetPackManifest,
  BackgroundGlint,
  ClipSpec,
  DesktopStateSnapshot,
  SegmentSpec,
  SoundKey,
  TouchGesture,
  TouchZone,
} from "../types";
import {
  DESKTOP_VALID_ACTIVITY_MODES,
  DESKTOP_VALID_AFFECT_FLAVORS,
} from "../types";

export interface StateResolutionContext {
  docked?: boolean;
  edgeWave?: boolean;
  dragging?: boolean;
  foodName?: string;
  foodActionHint?: string;
  touchZone?: TouchZone;
  touchGesture?: TouchGesture;
}

export type ResolutionReason =
  | "drag"
  | "sleep_override"
  | "edge_peek"
  | "feed"
  | "touch"
  | "background_glint"
  | "affect_flavor"
  | "awake_recently"
  | "activity_mode"
  | "fallback";

export interface ResolvedClipDecision {
  clipId: string;
  sound: SoundKey | null;
  reason: ResolutionReason;
  oneShot: boolean;
}

const VALID_MODES = new Set<string>(DESKTOP_VALID_ACTIVITY_MODES);
const VALID_FLAVORS = new Set<string>(DESKTOP_VALID_AFFECT_FLAVORS);

const GLINT_TO_MAPPING_KEY: Record<
  Exclude<BackgroundGlint, "none" | "approval">,
  keyof AssetPackManifest["stateMapping"]["background_glint"]
> = {
  thinking: "think",
  tool: "tool",
  note: "note",
  coding: "code",
  result: "result",
};

function pickExistingClip(
  manifest: AssetPackManifest,
  candidates: readonly (string | undefined)[],
): string {
  for (const id of candidates) {
    if (id && id in manifest.clips) {
      return id;
    }
  }
  if ("idle" in manifest.clips) {
    return "idle";
  }
  const first = Object.keys(manifest.clips)[0];
  return first ?? "idle";
}

function resolveFoodClip(
  manifest: AssetPackManifest,
  foodName?: string,
  foodActionHint?: string,
): string {
  const feed = manifest.stateMapping.feed;
  if (foodActionHint && foodActionHint in manifest.clips) {
    return foodActionHint;
  }

  const normalized = (foodName ?? "").trim().toLowerCase();
  if (normalized) {
    const entries = Object.entries(feed.keywords).sort(
      (a, b) => b[0].length - a[0].length,
    );
    for (const [keyword, clipId] of entries) {
      if (keyword && normalized.includes(keyword.toLowerCase())) {
        return pickExistingClip(manifest, [clipId, feed.snack, feed.default]);
      }
    }
    return pickExistingClip(manifest, [feed.snack, feed.default]);
  }
  return pickExistingClip(manifest, [feed.default, feed.snack]);
}

export const GENTLE_STROKE_POOL = [
  "click_shy",
  "act_hum",
  "act_tail_pat",
  "click_happy",
] as const;

/**
 * Picks a gentle petting reaction from available clips in `GENTLE_STROKE_POOL`,
 * avoiding immediate repeats and never selecting `click_tickle`.
 */
export function pickGentleStrokeClip(
  manifest: AssetPackManifest,
  lastClipId?: string,
  rng: () => number = Math.random,
): string {
  const available = GENTLE_STROKE_POOL.filter((id) => id in manifest.clips);
  if (available.length === 0) {
    return pickExistingClip(manifest, ["click_shy", "click_happy"]);
  }
  const nonRepeating =
    available.length > 1 && lastClipId
      ? available.filter((id) => id !== lastClipId)
      : available;
  const pool = nonRepeating.length > 0 ? nonRepeating : available;
  const raw = rng();
  const clamped = Number.isFinite(raw) ? Math.max(0, Math.min(0.999999, raw)) : 0;
  return pool[Math.floor(clamped * pool.length)] ?? pool[0];
}

function getDominantAffect(
  snapshot: DesktopStateSnapshot | null,
): { flavorId: AffectFlavorId; stage: string } | null {
  if (!snapshot) {
    return null;
  }
  const active = snapshot.affect?.active_items?.[0];
  if (active && VALID_FLAVORS.has(active.flavor_id)) {
    return {
      flavorId: active.flavor_id,
      stage: (active.stage || "active").toLowerCase(),
    };
  }
  const microFlavor = snapshot.micro_state?.mood_flavor;
  if (microFlavor && microFlavor !== "neutral" && VALID_FLAVORS.has(microFlavor)) {
    return { flavorId: microFlavor, stage: "active" };
  }
  return null;
}

/**
 * Deterministic Core 24 (+ Extended 106 slot) MUAI state -> clip resolver.
 * Strictly honors P1 sleep precedence (`休眠` -> `act_nap`, silent) and
 * `angry` `cooling` -> `click_shy`.
 */
export function resolveClipForState(
  manifest: AssetPackManifest,
  snapshot: DesktopStateSnapshot | null,
  context: StateResolutionContext = {},
): ResolvedClipDecision {
  const sm = manifest.stateMapping;

  if (context.dragging) {
    return {
      clipId: pickExistingClip(manifest, [sm.touch.drag]),
      sound: null,
      reason: "drag",
      oneShot: false,
    };
  }

  const isSleeping =
    snapshot?.activity_mode === "休眠" ||
    snapshot?.micro_state?.is_sleeping === true;

  if (isSleeping) {
    const sleepEntry = sm.activity_mode["休眠"];
    return {
      clipId: pickExistingClip(manifest, [
        sleepEntry.primary,
        ...sleepEntry.fallbacks,
      ]),
      sound: null,
      reason: "sleep_override",
      oneShot: false,
    };
  }

  if (context.docked) {
    const edgeClip = context.edgeWave ? sm.edge_peek.wave : sm.edge_peek.peek;
    return {
      clipId: pickExistingClip(manifest, [edgeClip, sm.edge_peek.peek]),
      sound: null,
      reason: "edge_peek",
      oneShot: Boolean(context.edgeWave),
    };
  }

  if (context.foodActionHint || context.foodName !== undefined) {
    return {
      clipId: resolveFoodClip(manifest, context.foodName, context.foodActionHint),
      sound: sm.feed.sound,
      reason: "feed",
      oneShot: true,
    };
  }

  const dominantAffect = getDominantAffect(snapshot);

  if (context.touchZone || context.touchGesture) {
    const zone = context.touchZone ?? "head";
    const zoneBinding = sm.touch.zones[zone];
    if (
      dominantAffect?.flavorId === "angry" &&
      dominantAffect.stage === "cooling"
    ) {
      return {
        clipId: pickExistingClip(manifest, [
          "click_shy",
          sm.affect_flavors.flustered.primary,
          zoneBinding.clip,
        ]),
        sound: "nya",
        reason: "touch",
        oneShot: true,
      };
    }

    if (context.touchGesture === "double_tap") {
      return {
        clipId: pickExistingClip(manifest, [
          sm.touch.double_tap,
          zoneBinding.clip,
        ]),
        sound: zoneBinding.sound,
        reason: "touch",
        oneShot: true,
      };
    }
    if (context.touchGesture === "stroke") {
      const preferredStroke =
        sm.touch.stroke === "click_tickle" ? "click_shy" : sm.touch.stroke;
      return {
        clipId: pickExistingClip(manifest, [
          preferredStroke,
          "click_shy",
          "click_happy",
        ]),
        sound: zone === "cheek" ? "nya" : zoneBinding.sound,
        reason: "touch",
        oneShot: true,
      };
    }
    return {
      clipId: pickExistingClip(manifest, [zoneBinding.clip, sm.touch.tap]),
      sound: zoneBinding.sound,
      reason: "touch",
      oneShot: true,
    };
  }

  const glint =
    snapshot?.background_glint ?? snapshot?.micro_state?.background_glint ?? "none";
  if (glint !== "none" && glint !== "approval" && glint in GLINT_TO_MAPPING_KEY) {
    const mapKey =
      GLINT_TO_MAPPING_KEY[glint as Exclude<BackgroundGlint, "none" | "approval">];
    return {
      clipId: pickExistingClip(manifest, [sm.background_glint[mapKey]]),
      sound: null,
      reason: "background_glint",
      oneShot: glint === "result",
    };
  }

  if (dominantAffect) {
    if (
      dominantAffect.flavorId === "angry" &&
      dominantAffect.stage === "cooling"
    ) {
      return {
        clipId: pickExistingClip(manifest, [
          "click_shy",
          sm.affect_flavors.flustered.primary,
          ...sm.affect_flavors.flustered.fallbacks,
        ]),
        sound: null,
        reason: "affect_flavor",
        oneShot: false,
      };
    }
    const entry = sm.affect_flavors[dominantAffect.flavorId];
    return {
      clipId: pickExistingClip(manifest, [entry.primary, ...entry.fallbacks]),
      sound: entry.sound ?? null,
      reason: "affect_flavor",
      oneShot: false,
    };
  }

  if (
    snapshot?.micro_state?.is_awake_recently &&
    "act_stretch" in manifest.clips
  ) {
    return {
      clipId: "act_stretch",
      sound: null,
      reason: "awake_recently",
      oneShot: true,
    };
  }

  const rawMode = snapshot?.activity_mode ?? "活跃";
  const mode: ActivityMode = VALID_MODES.has(rawMode)
    ? (rawMode as ActivityMode)
    : "活跃";
  const modeEntry = sm.activity_mode[mode];
  return {
    clipId: pickExistingClip(manifest, [
      modeEntry.primary,
      ...modeEntry.fallbacks,
    ]),
    sound: modeEntry.sound ?? null,
    reason: "activity_mode",
    oneShot: false,
  };
}

export type ActionStage = "start" | "loop" | "end";

export interface PlaybackSample {
  rootClipId: string;
  activeClipId: string;
  stage: ActionStage;
  frameIndex: number;
  startFrame: number;
  endFrame: number;
  totalFrames: number;
  clipChanged: boolean;
  stageChanged: boolean;
  completedOneShot: boolean;
}

interface ActiveSegmentRuntime {
  clipId: string;
  startFrame: number;
  endFrame: number;
  fps: number;
  looping: boolean;
}

function getClipFrameCount(clip: ClipSpec): number {
  if (clip.spritesheet) {
    return Math.max(1, clip.spritesheet.frameCount);
  }
  return Math.max(1, Math.round(clip.fps));
}

function resolveSegmentRuntime(
  manifest: AssetPackManifest,
  rootClipId: string,
  stage: ActionStage,
  segment: SegmentSpec | undefined,
  looping: boolean,
): ActiveSegmentRuntime {
  if (segment && "clip" in segment && segment.clip in manifest.clips) {
    const refSpec = manifest.clips[segment.clip];
    const total = getClipFrameCount(refSpec);
    return {
      clipId: segment.clip,
      startFrame: 0,
      endFrame: total - 1,
      fps: refSpec.fps,
      looping,
    };
  }

  const rootSpec = manifest.clips[rootClipId] ?? manifest.clips.idle;
  const total = getClipFrameCount(rootSpec);
  if (segment && "startFrame" in segment) {
    const sf = Math.max(0, Math.min(total - 1, segment.startFrame));
    const ef = Math.max(sf, Math.min(total - 1, segment.endFrame));
    return {
      clipId: rootClipId,
      startFrame: sf,
      endFrame: ef,
      fps: rootSpec.fps,
      looping,
    };
  }

  return {
    clipId: rootClipId,
    startFrame: 0,
    endFrame: total - 1,
    fps: rootSpec.fps,
    looping: stage === "loop" ? looping : false,
  };
}

/**
 * 3-stage `Start -> Loop -> End` action state machine supporting both
 * sub-clip segment references (`{ clip }`) and frame-range segments
 * (`{ startFrame, endFrame }`).
 */
export class PetActionStateMachine {
  private manifest: AssetPackManifest;
  private rootClipId: string;
  private baseClipId: string;
  private stage: ActionStage = "loop";
  private runtime: ActiveSegmentRuntime;
  private frameAccumulator = 0;
  private currentFrame = 0;
  private isOneShot = false;
  private returnClipId: string | null = null;
  private pendingTransition: {
    clipId: string;
    oneShot: boolean;
    returnClipId: string | null;
  } | null = null;

  constructor(manifest: AssetPackManifest, initialClipId = "idle") {
    this.manifest = manifest;
    const safeInitial = pickExistingClip(manifest, [initialClipId]);
    this.rootClipId = safeInitial;
    this.baseClipId = safeInitial;
    this.runtime = this.enterRootClip(safeInitial, false, null);
  }

  setManifest(manifest: AssetPackManifest, initialClipId?: string): void {
    this.manifest = manifest;
    const target = pickExistingClip(manifest, [
      initialClipId ?? this.rootClipId,
      this.baseClipId,
    ]);
    this.baseClipId = target;
    this.pendingTransition = null;
    this.runtime = this.enterRootClip(target, false, null);
  }

  setBaseClip(clipId: string): void {
    this.baseClipId = pickExistingClip(this.manifest, [clipId]);
  }

  getState(): PlaybackSample {
    const totalFrames = Math.max(
      1,
      this.runtime.endFrame - this.runtime.startFrame + 1,
    );
    return {
      rootClipId: this.rootClipId,
      activeClipId: this.runtime.clipId,
      stage: this.stage,
      frameIndex: this.currentFrame,
      startFrame: this.runtime.startFrame,
      endFrame: this.runtime.endFrame,
      totalFrames,
      clipChanged: false,
      stageChanged: false,
      completedOneShot: false,
    };
  }

  transitionTo(
    clipId: string,
    options: {
      immediate?: boolean;
      oneShot?: boolean;
      returnClipId?: string;
    } = {},
  ): PlaybackSample {
    const safeTarget = pickExistingClip(this.manifest, [clipId]);
    const oneShot = Boolean(options.oneShot);
    const returnClip = options.returnClipId
      ? pickExistingClip(this.manifest, [options.returnClipId])
      : this.baseClipId;

    if (!oneShot) {
      this.baseClipId = safeTarget;
    }

    if (
      safeTarget === this.rootClipId &&
      this.stage !== "end" &&
      !options.immediate &&
      !oneShot
    ) {
      return this.getState();
    }

    const currentSpec = this.manifest.clips[this.rootClipId];
    const hasEndSegment = Boolean(currentSpec?.segments?.end);

    if (!options.immediate && hasEndSegment && this.stage !== "end") {
      this.pendingTransition = {
        clipId: safeTarget,
        oneShot,
        returnClipId: oneShot ? returnClip : null,
      };
      this.stage = "end";
      this.runtime = resolveSegmentRuntime(
        this.manifest,
        this.rootClipId,
        "end",
        currentSpec.segments?.end,
        false,
      );
      this.frameAccumulator = 0;
      this.currentFrame = this.runtime.startFrame;
      return {
        ...this.getState(),
        stageChanged: true,
        clipChanged: this.runtime.clipId !== this.rootClipId,
      };
    }

    const prevActive = this.runtime.clipId;
    const prevStage = this.stage;
    this.pendingTransition = null;
    this.runtime = this.enterRootClip(
      safeTarget,
      oneShot,
      oneShot ? returnClip : null,
    );
    return {
      ...this.getState(),
      clipChanged: this.runtime.clipId !== prevActive,
      stageChanged: this.stage !== prevStage,
    };
  }

  requestExit(): PlaybackSample {
    const currentSpec = this.manifest.clips[this.rootClipId];
    if (currentSpec?.segments?.end && this.stage !== "end") {
      this.stage = "end";
      this.runtime = resolveSegmentRuntime(
        this.manifest,
        this.rootClipId,
        "end",
        currentSpec.segments.end,
        false,
      );
      this.frameAccumulator = 0;
      this.currentFrame = this.runtime.startFrame;
      return { ...this.getState(), stageChanged: true };
    }
    return this.getState();
  }

  step(rawDtSeconds: number): PlaybackSample {
    const dt =
      Number.isFinite(rawDtSeconds) && rawDtSeconds > 0 ? rawDtSeconds : 0;
    const prevActive = this.runtime.clipId;
    const prevStage = this.stage;
    let completedOneShot = false;

    const span = Math.max(
      1,
      this.runtime.endFrame - this.runtime.startFrame + 1,
    );
    this.frameAccumulator += dt * this.runtime.fps;
    const wholeSteps = Math.floor(this.frameAccumulator);

    if (wholeSteps > 0) {
      this.frameAccumulator -= wholeSteps;
      const relative = this.currentFrame - this.runtime.startFrame + wholeSteps;

      if (this.stage === "start") {
        if (relative >= span) {
          this.enterLoopStage();
        } else {
          this.currentFrame = this.runtime.startFrame + relative;
        }
      } else if (this.stage === "loop") {
        if (this.runtime.looping) {
          this.currentFrame = this.runtime.startFrame + (relative % span);
        } else if (relative >= span) {
          const spec = this.manifest.clips[this.rootClipId];
          if (spec?.segments?.end) {
            this.stage = "end";
            this.runtime = resolveSegmentRuntime(
              this.manifest,
              this.rootClipId,
              "end",
              spec.segments.end,
              false,
            );
            this.currentFrame = this.runtime.startFrame;
            this.frameAccumulator = 0;
          } else {
            completedOneShot = true;
            this.finishCurrentClip();
          }
        } else {
          this.currentFrame = this.runtime.startFrame + relative;
        }
      } else {
        // stage === "end"
        if (relative >= span) {
          completedOneShot = this.isOneShot;
          this.finishCurrentClip();
        } else {
          this.currentFrame = this.runtime.startFrame + relative;
        }
      }
    }

    return {
      ...this.getState(),
      clipChanged: this.runtime.clipId !== prevActive,
      stageChanged: this.stage !== prevStage,
      completedOneShot,
    };
  }

  private enterRootClip(
    clipId: string,
    oneShot: boolean,
    returnClipId: string | null,
  ): ActiveSegmentRuntime {
    this.rootClipId = clipId;
    this.isOneShot = oneShot;
    this.returnClipId = returnClipId;
    this.frameAccumulator = 0;

    const spec = this.manifest.clips[clipId] ?? this.manifest.clips.idle;
    if (spec.segments?.start) {
      this.stage = "start";
      const rt = resolveSegmentRuntime(
        this.manifest,
        clipId,
        "start",
        spec.segments.start,
        false,
      );
      this.currentFrame = rt.startFrame;
      return rt;
    }

    this.stage = "loop";
    const shouldLoop = !oneShot && spec.loop;
    const rt = resolveSegmentRuntime(
      this.manifest,
      clipId,
      "loop",
      spec.segments?.loop,
      shouldLoop,
    );
    this.currentFrame = rt.startFrame;
    return rt;
  }

  private enterLoopStage(): void {
    const spec = this.manifest.clips[this.rootClipId] ?? this.manifest.clips.idle;
    this.stage = "loop";
    const shouldLoop = !this.isOneShot && spec.loop;
    this.runtime = resolveSegmentRuntime(
      this.manifest,
      this.rootClipId,
      "loop",
      spec.segments?.loop,
      shouldLoop,
    );
    this.currentFrame = this.runtime.startFrame;
    this.frameAccumulator = 0;
  }

  private finishCurrentClip(): void {
    if (this.pendingTransition) {
      const next = this.pendingTransition;
      this.pendingTransition = null;
      this.runtime = this.enterRootClip(
        next.clipId,
        next.oneShot,
        next.returnClipId,
      );
      return;
    }

    const fallbackNext = this.returnClipId ?? this.baseClipId;
    const safeNext = pickExistingClip(this.manifest, [fallbackNext]);
    this.runtime = this.enterRootClip(safeNext, false, null);
  }
}
