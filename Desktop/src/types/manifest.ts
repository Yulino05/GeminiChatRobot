import {
  DESKTOP_VALID_ACTIVITY_MODES,
  DESKTOP_VALID_AFFECT_FLAVORS,
  type ActivityMode,
  type AffectFlavorId,
  type TouchZone,
} from "./bridge";

export const MANIFEST_SCHEMA_VERSION = 1 as const;

export const CANONICAL_SOUND_KEYS = [
  "alert",
  "bonk",
  "hiss",
  "land",
  "nom",
  "nya",
  "palm",
] as const;
export type SoundKey = (typeof CANONICAL_SOUND_KEYS)[number];

export type AssetKind = "spritesheet" | "webm" | "static";
export type PackTier = "core" | "full" | "static";
export type ClipTier = "core" | "extended";

export const CORE_24_CLIPS = [
  "idle",
  "move_step",
  "whisper_daydream",
  "act_yawn",
  "act_nap",
  "click_happy",
  "play_pet_cat",
  "click_shy",
  "act_spin",
  "bal_frown",
  "play_gamer_rage",
  "work_wait",
  "bal_zero",
  "eat_token",
  "eat_snack",
  "drag",
  "click_wave",
  "click_tickle",
  "work_think",
  "work_tool",
  "act_note",
  "act_code",
  "work_result",
  "whisper_screen",
] as const;
export type Core24ClipId = (typeof CORE_24_CLIPS)[number];

export interface SpritesheetSpec {
  cols: number;
  rows: number;
  frameCount: number;
  frameW: number;
  frameH: number;
}

export interface FrameRangeSegment {
  startFrame: number;
  endFrame: number;
}

export interface ClipRefSegment {
  clip: string;
}

export type SegmentSpec = FrameRangeSegment | ClipRefSegment;

export interface ClipSegments {
  start?: SegmentSpec;
  loop?: SegmentSpec;
  end?: SegmentSpec;
}

export interface ClipSpec {
  files: string[];
  fps: number;
  renderScale: number;
  renderOffsetY: number;
  loop: boolean;
  tier: ClipTier;
  spritesheet?: SpritesheetSpec;
  segments?: ClipSegments;
}

export interface StateMappingEntry {
  primary: string;
  fallbacks: string[];
  sound?: SoundKey;
}

export interface TouchZoneBinding {
  clip: string;
  sound: SoundKey;
}

export interface StateMapping {
  activity_mode: Record<ActivityMode, StateMappingEntry>;
  affect_flavors: Record<AffectFlavorId, StateMappingEntry>;
  feed: {
    default: string;
    snack: string;
    sound: SoundKey;
    keywords: Record<string, string>;
  };
  touch: {
    drag: string;
    tap: string;
    double_tap: string;
    stroke: string;
    zones: Record<TouchZone, TouchZoneBinding>;
    landSound?: SoundKey;
  };
  background_glint: {
    think: string;
    tool: string;
    note: string;
    code: string;
    result: string;
  };
  edge_peek: {
    peek: string;
    wave: string;
  };
}

export interface AssetPackManifest {
  schemaVersion: 1;
  packId: string;
  displayName: string;
  assetKind: AssetKind;
  tier?: PackTier;
  frameW: number;
  frameH: number;
  fallbackIdle: string;
  sounds: Record<SoundKey, string>;
  stateMapping: StateMapping;
  clips: Record<string, ClipSpec>;
}

export class ManifestValidationError extends Error {
  readonly errors: readonly string[];

  constructor(errors: readonly string[]) {
    super(`Invalid asset pack manifest: ${errors.join("; ")}`);
    this.name = "ManifestValidationError";
    this.errors = [...errors];
  }
}

const CLIP_ID_RE = /^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$/;
const RELATIVE_PATH_RE =
  /^(?!\/)(?!.*(?:^|\/)\.\.?(?:\/|$))[A-Za-z0-9._-]+(?:\/[A-Za-z0-9._-]+)*$/;

const SOUND_KEY_SET = new Set<string>(CANONICAL_SOUND_KEYS);
const ASSET_KIND_SET = new Set<string>(["spritesheet", "webm", "static"]);
const PACK_TIER_SET = new Set<string>(["core", "full", "static"]);
const CLIP_TIER_SET = new Set<string>(["core", "extended"]);
const SEGMENT_KEY_SET = new Set<string>(["start", "loop", "end"]);

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isStrictIntInRange(
  value: unknown,
  min: number,
  max: number | null,
): value is number {
  if (typeof value !== "number" || !Number.isInteger(value)) {
    return false;
  }
  if (value < min) {
    return false;
  }
  if (max !== null && value > max) {
    return false;
  }
  return true;
}

function isFiniteNumberInRange(
  value: unknown,
  min: number,
  max: number,
  exclusiveMin = false,
): value is number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return false;
  }
  if (exclusiveMin ? value <= min : value < min) {
    return false;
  }
  if (value > max) {
    return false;
  }
  return true;
}

export function validateClipId(value: unknown): string {
  if (typeof value !== "string" || !CLIP_ID_RE.test(value)) {
    throw new ManifestValidationError([
      `invalid snake_case identifier: ${String(value)}`,
    ]);
  }
  return value;
}

export function validateSafeRelativePath(value: unknown): string {
  if (typeof value !== "string" || value.length === 0) {
    throw new ManifestValidationError([
      "relative path must be a non-empty string",
    ]);
  }
  if (value.length > 260) {
    throw new ManifestValidationError([
      `relative path exceeds 260 characters: ${value.slice(0, 32)}`,
    ]);
  }
  if (value.includes("\\") || value.includes(":")) {
    throw new ManifestValidationError([
      `unsafe path characters in relative path: ${value}`,
    ]);
  }
  for (let i = 0; i < value.length; i += 1) {
    if (value.charCodeAt(i) < 32 || value.charCodeAt(i) === 127) {
      throw new ManifestValidationError([
        "control characters are forbidden in relative path",
      ]);
    }
  }
  if (!RELATIVE_PATH_RE.test(value)) {
    throw new ManifestValidationError([`invalid relative path: ${value}`]);
  }
  const segments = value.split("/");
  if (segments.some((seg) => seg === "" || seg === "." || seg === "..")) {
    throw new ManifestValidationError([
      `path traversal detected in relative path: ${value}`,
    ]);
  }
  return value;
}

export interface ValidateManifestOptions {
  /** Require all Core 24 clip keys to exist in `clips` (defaults to `true`). */
  requireCore24?: boolean;
}

export function validateManifest(
  raw: unknown,
  options: ValidateManifestOptions = {},
): string[] {
  const errors: string[] = [];
  if (!isPlainObject(raw)) {
    return ["manifest root must be a JSON object"];
  }

  const requiredTop = [
    "schemaVersion",
    "packId",
    "displayName",
    "assetKind",
    "frameW",
    "frameH",
    "fallbackIdle",
    "sounds",
    "stateMapping",
    "clips",
  ] as const;
  const allowedTop = new Set<string>([...requiredTop, "tier"]);

  for (const key of requiredTop) {
    if (!(key in raw)) {
      errors.push(`missing required top-level key: ${key}`);
    }
  }
  for (const key of Object.keys(raw)) {
    if (!allowedTop.has(key)) {
      errors.push(`unexpected top-level key: ${key}`);
    }
  }
  if (errors.length > 0) {
    return errors;
  }

  if (
    typeof raw.schemaVersion !== "number" ||
    !Number.isInteger(raw.schemaVersion) ||
    raw.schemaVersion !== MANIFEST_SCHEMA_VERSION
  ) {
    errors.push("schemaVersion must equal integer 1");
  }

  if (typeof raw.packId !== "string" || !CLIP_ID_RE.test(raw.packId)) {
    errors.push(`invalid packId: ${String(raw.packId)}`);
  }

  if (
    typeof raw.displayName !== "string" ||
    raw.displayName.length < 1 ||
    raw.displayName.length > 120
  ) {
    errors.push("displayName must be a string of length 1..120");
  }

  const assetKind = raw.assetKind;
  if (typeof assetKind !== "string" || !ASSET_KIND_SET.has(assetKind)) {
    errors.push(`invalid assetKind: ${String(assetKind)}`);
  }

  if ("tier" in raw) {
    if (typeof raw.tier !== "string" || !PACK_TIER_SET.has(raw.tier)) {
      errors.push(`invalid tier: ${String(raw.tier)}`);
    }
  }

  if (!isStrictIntInRange(raw.frameW, 1, 4096)) {
    errors.push("frameW must be an integer in 1..4096");
  }
  if (!isStrictIntInRange(raw.frameH, 1, 4096)) {
    errors.push("frameH must be an integer in 1..4096");
  }

  try {
    validateSafeRelativePath(raw.fallbackIdle);
  } catch (err) {
    errors.push(
      `fallbackIdle: ${err instanceof Error ? err.message : String(err)}`,
    );
  }

  if (!isPlainObject(raw.sounds)) {
    errors.push("sounds must be an object");
  } else {
    const sounds = raw.sounds;
    const soundKeys = Object.keys(sounds);
    if (
      soundKeys.length !== CANONICAL_SOUND_KEYS.length ||
      CANONICAL_SOUND_KEYS.some((k) => !(k in sounds))
    ) {
      errors.push(
        `sounds keys must match canonical set: ${CANONICAL_SOUND_KEYS.join(", ")}`,
      );
    }
    for (const [skey, spath] of Object.entries(sounds)) {
      if (!SOUND_KEY_SET.has(skey)) {
        errors.push(`unexpected sound key: ${skey}`);
        continue;
      }
      try {
        validateSafeRelativePath(spath);
      } catch (err) {
        errors.push(
          `sounds.${skey}: ${err instanceof Error ? err.message : String(err)}`,
        );
      }
    }
  }

  if (!isPlainObject(raw.clips) || Object.keys(raw.clips).length < 1) {
    errors.push("clips must be a non-empty object");
    return errors;
  }

  const clips = raw.clips;
  const clipIds = new Set(Object.keys(clips));

  const requireCore24 = options.requireCore24 ?? true;
  if (requireCore24) {
    const missingCore = CORE_24_CLIPS.filter((id) => !clipIds.has(id));
    if (missingCore.length > 0) {
      errors.push(`missing required Core 24 clips: ${missingCore.join(", ")}`);
    }
  }

  for (const [clipId, clipVal] of Object.entries(clips)) {
    if (!CLIP_ID_RE.test(clipId)) {
      errors.push(`invalid clip id: ${clipId}`);
      continue;
    }
    if (!isPlainObject(clipVal)) {
      errors.push(`clip '${clipId}' must be an object`);
      continue;
    }

    const reqClipKeys = [
      "files",
      "fps",
      "renderScale",
      "renderOffsetY",
      "loop",
      "tier",
    ];
    const allowedClipKeys = new Set([...reqClipKeys, "spritesheet", "segments"]);
    for (const reqKey of reqClipKeys) {
      if (!(reqKey in clipVal)) {
        errors.push(`clip '${clipId}' missing key: ${reqKey}`);
      }
    }
    for (const k of Object.keys(clipVal)) {
      if (!allowedClipKeys.has(k)) {
        errors.push(`clip '${clipId}' unexpected key: ${k}`);
      }
    }

    const files = clipVal.files;
    if (!Array.isArray(files) || files.length === 0) {
      errors.push(`clip '${clipId}' files must be a non-empty array`);
    } else {
      for (const item of files) {
        try {
          validateSafeRelativePath(item);
        } catch (err) {
          errors.push(
            `clip '${clipId}' file: ${err instanceof Error ? err.message : String(err)}`,
          );
        }
      }
    }

    if (!isFiniteNumberInRange(clipVal.fps, 0, 120, true)) {
      errors.push(`clip '${clipId}' fps must be a finite number in (0, 120]`);
    }
    if (!isFiniteNumberInRange(clipVal.renderScale, 0, 4, true)) {
      errors.push(
        `clip '${clipId}' renderScale must be a finite number in (0, 4]`,
      );
    }
    if (!isFiniteNumberInRange(clipVal.renderOffsetY, -1000, 1000, false)) {
      errors.push(
        `clip '${clipId}' renderOffsetY must be a finite number in [-1000, 1000]`,
      );
    }
    if (typeof clipVal.loop !== "boolean") {
      errors.push(`clip '${clipId}' loop must be boolean`);
    }
    if (typeof clipVal.tier !== "string" || !CLIP_TIER_SET.has(clipVal.tier)) {
      errors.push(`clip '${clipId}' tier must be 'core' or 'extended'`);
    }

    let knownFrameCount: number | null = null;
    if ("spritesheet" in clipVal) {
      const sp = clipVal.spritesheet;
      if (!isPlainObject(sp)) {
        errors.push(`clip '${clipId}' spritesheet must be an object`);
      } else {
        const reqSp = ["cols", "rows", "frameCount", "frameW", "frameH"];
        const spKeys = Object.keys(sp);
        if (
          spKeys.length !== reqSp.length ||
          reqSp.some((k) => !(k in sp))
        ) {
          errors.push(
            `clip '${clipId}' spritesheet keys must be ${reqSp.join(", ")}`,
          );
        } else {
          const colsOk = isStrictIntInRange(sp.cols, 1, 64);
          const rowsOk = isStrictIntInRange(sp.rows, 1, 64);
          const countOk = isStrictIntInRange(sp.frameCount, 1, null);
          const fwOk = isStrictIntInRange(sp.frameW, 1, 4096);
          const fhOk = isStrictIntInRange(sp.frameH, 1, 4096);
          if (!colsOk) {
            errors.push(`clip '${clipId}' spritesheet.cols must be int in 1..64`);
          }
          if (!rowsOk) {
            errors.push(`clip '${clipId}' spritesheet.rows must be int in 1..64`);
          }
          if (!countOk) {
            errors.push(`clip '${clipId}' spritesheet.frameCount must be int >= 1`);
          }
          if (!fwOk) {
            errors.push(
              `clip '${clipId}' spritesheet.frameW must be int in 1..4096`,
            );
          }
          if (!fhOk) {
            errors.push(
              `clip '${clipId}' spritesheet.frameH must be int in 1..4096`,
            );
          }
          if (colsOk && rowsOk && countOk && Array.isArray(files)) {
            knownFrameCount = sp.frameCount as number;
            const expectedSheets = Math.ceil(
              (sp.frameCount as number) / ((sp.cols as number) * (sp.rows as number)),
            );
            if (files.length !== expectedSheets) {
              errors.push(
                `clip '${clipId}' spritesheet expects ${expectedSheets} files, got ${files.length}`,
              );
            }
          }
        }
      }
    } else if (assetKind === "spritesheet") {
      errors.push(
        `clip '${clipId}' missing spritesheet metadata in spritesheet pack`,
      );
    }

    if ("segments" in clipVal) {
      const segs = clipVal.segments;
      if (!isPlainObject(segs)) {
        errors.push(`clip '${clipId}' segments must be an object`);
      } else {
        for (const [segName, segVal] of Object.entries(segs)) {
          if (!SEGMENT_KEY_SET.has(segName)) {
            errors.push(`clip '${clipId}' invalid segment key: ${segName}`);
            continue;
          }
          if (!isPlainObject(segVal)) {
            errors.push(
              `clip '${clipId}' segment '${segName}' must be an object`,
            );
            continue;
          }
          const segKeys = Object.keys(segVal).sort();
          if (segKeys.length === 1 && segKeys[0] === "clip") {
            const refClip = segVal.clip;
            if (typeof refClip !== "string" || !clipIds.has(refClip)) {
              errors.push(
                `clip '${clipId}' segment '${segName}' references unknown clip '${String(refClip)}'`,
              );
            }
          } else if (
            segKeys.length === 2 &&
            segKeys[0] === "endFrame" &&
            segKeys[1] === "startFrame"
          ) {
            const sf = segVal.startFrame;
            const ef = segVal.endFrame;
            if (
              !isStrictIntInRange(sf, 0, null) ||
              !isStrictIntInRange(ef, 0, null) ||
              ef < sf
            ) {
              errors.push(
                `clip '${clipId}' segment '${segName}' has invalid frame range`,
              );
            } else if (knownFrameCount !== null && ef >= knownFrameCount) {
              errors.push(
                `clip '${clipId}' segment '${segName}' endFrame ${ef} exceeds frameCount ${knownFrameCount}`,
              );
            }
          } else {
            errors.push(`clip '${clipId}' segment '${segName}' invalid shape`);
          }
        }
      }
    }
  }

  const sm = raw.stateMapping;
  if (!isPlainObject(sm)) {
    errors.push("stateMapping must be an object");
    return errors;
  }

  const expectedSmKeys = [
    "activity_mode",
    "affect_flavors",
    "feed",
    "touch",
    "background_glint",
    "edge_peek",
  ];
  const smKeys = Object.keys(sm);
  if (
    smKeys.length !== expectedSmKeys.length ||
    expectedSmKeys.some((k) => !(k in sm))
  ) {
    errors.push(
      `stateMapping keys mismatch: got ${smKeys.sort().join(", ")}`,
    );
    return errors;
  }

  const checkEntry = (prefix: string, entry: unknown): void => {
    if (!isPlainObject(entry)) {
      errors.push(`${prefix} must be an object`);
      return;
    }
    const allowedEntryKeys = new Set(["primary", "fallbacks", "sound"]);
    for (const k of Object.keys(entry)) {
      if (!allowedEntryKeys.has(k)) {
        errors.push(`${prefix} unexpected key: ${k}`);
      }
    }
    if (typeof entry.primary !== "string" || !clipIds.has(entry.primary)) {
      errors.push(`${prefix}.primary references missing clip '${String(entry.primary)}'`);
    }
    if (!Array.isArray(entry.fallbacks)) {
      errors.push(`${prefix}.fallbacks must be an array`);
    } else {
      for (const fb of entry.fallbacks) {
        if (typeof fb !== "string" || !clipIds.has(fb)) {
          errors.push(`${prefix}.fallbacks references missing clip '${String(fb)}'`);
        }
      }
    }
    if ("sound" in entry) {
      if (typeof entry.sound !== "string" || !SOUND_KEY_SET.has(entry.sound)) {
        errors.push(`${prefix}.sound invalid: '${String(entry.sound)}'`);
      }
    }
  };

  const actMap = sm.activity_mode;
  if (
    !isPlainObject(actMap) ||
    Object.keys(actMap).length !== DESKTOP_VALID_ACTIVITY_MODES.length ||
    DESKTOP_VALID_ACTIVITY_MODES.some((m) => !(m in actMap))
  ) {
    errors.push("stateMapping.activity_mode must cover all 4 activity modes");
  } else {
    for (const mode of DESKTOP_VALID_ACTIVITY_MODES) {
      checkEntry(`stateMapping.activity_mode.${mode}`, actMap[mode]);
    }
  }

  const affMap = sm.affect_flavors;
  if (
    !isPlainObject(affMap) ||
    Object.keys(affMap).length !== DESKTOP_VALID_AFFECT_FLAVORS.length ||
    DESKTOP_VALID_AFFECT_FLAVORS.some((f) => !(f in affMap))
  ) {
    errors.push("stateMapping.affect_flavors must cover all 8 affect flavors");
  } else {
    for (const flavor of DESKTOP_VALID_AFFECT_FLAVORS) {
      checkEntry(`stateMapping.affect_flavors.${flavor}`, affMap[flavor]);
    }
  }

  const feed = sm.feed;
  if (!isPlainObject(feed)) {
    errors.push("stateMapping.feed must be an object");
  } else {
    const allowedFeed = new Set(["default", "snack", "sound", "keywords"]);
    for (const k of Object.keys(feed)) {
      if (!allowedFeed.has(k)) {
        errors.push(`stateMapping.feed unexpected key: ${k}`);
      }
    }
    for (const fk of ["default", "snack"] as const) {
      if (typeof feed[fk] !== "string" || !clipIds.has(feed[fk])) {
        errors.push(
          `stateMapping.feed.${fk} references missing clip '${String(feed[fk])}'`,
        );
      }
    }
    if (typeof feed.sound !== "string" || !SOUND_KEY_SET.has(feed.sound)) {
      errors.push(`stateMapping.feed.sound invalid: '${String(feed.sound)}'`);
    }
    if (!isPlainObject(feed.keywords)) {
      errors.push("stateMapping.feed.keywords must be an object");
    } else {
      for (const [kw, target] of Object.entries(feed.keywords)) {
        if (typeof target !== "string" || !clipIds.has(target)) {
          errors.push(
            `stateMapping.feed.keywords['${kw}'] references missing clip '${String(target)}'`,
          );
        }
      }
    }
  }

  const touch = sm.touch;
  if (!isPlainObject(touch)) {
    errors.push("stateMapping.touch must be an object");
  } else {
    const allowedTouch = new Set([
      "drag",
      "tap",
      "double_tap",
      "stroke",
      "zones",
      "landSound",
    ]);
    for (const k of Object.keys(touch)) {
      if (!allowedTouch.has(k)) {
        errors.push(`stateMapping.touch unexpected key: ${k}`);
      }
    }
    for (const tk of ["drag", "tap", "double_tap", "stroke"] as const) {
      if (typeof touch[tk] !== "string" || !clipIds.has(touch[tk])) {
        errors.push(
          `stateMapping.touch.${tk} references missing clip '${String(touch[tk])}'`,
        );
      }
    }
    if ("landSound" in touch) {
      if (
        typeof touch.landSound !== "string" ||
        !SOUND_KEY_SET.has(touch.landSound)
      ) {
        errors.push(
          `stateMapping.touch.landSound invalid: '${String(touch.landSound)}'`,
        );
      }
    }
    const zones = touch.zones;
    if (
      !isPlainObject(zones) ||
      Object.keys(zones).length !== 3 ||
      !("head" in zones) ||
      !("cheek" in zones) ||
      !("body" in zones)
    ) {
      errors.push("stateMapping.touch.zones must cover head, cheek, body");
    } else {
      for (const zn of ["head", "cheek", "body"] as const) {
        const zspec = zones[zn];
        if (!isPlainObject(zspec)) {
          errors.push(`stateMapping.touch.zones.${zn} must be an object`);
          continue;
        }
        const allowedZone = new Set(["clip", "sound"]);
        for (const k of Object.keys(zspec)) {
          if (!allowedZone.has(k)) {
            errors.push(`stateMapping.touch.zones.${zn} unexpected key: ${k}`);
          }
        }
        if (typeof zspec.clip !== "string" || !clipIds.has(zspec.clip)) {
          errors.push(
            `stateMapping.touch.zones.${zn}.clip references missing clip '${String(zspec.clip)}'`,
          );
        }
        if (typeof zspec.sound !== "string" || !SOUND_KEY_SET.has(zspec.sound)) {
          errors.push(
            `stateMapping.touch.zones.${zn}.sound invalid: '${String(zspec.sound)}'`,
          );
        }
      }
    }
  }

  const glint = sm.background_glint;
  const reqGlint = ["think", "tool", "note", "code", "result"] as const;
  if (
    !isPlainObject(glint) ||
    Object.keys(glint).length !== reqGlint.length ||
    reqGlint.some((k) => !(k in glint))
  ) {
    errors.push(
      "stateMapping.background_glint must cover think, tool, note, code, result",
    );
  } else {
    for (const gk of reqGlint) {
      if (typeof glint[gk] !== "string" || !clipIds.has(glint[gk])) {
        errors.push(
          `stateMapping.background_glint.${gk} references missing clip '${String(glint[gk])}'`,
        );
      }
    }
  }

  const edge = sm.edge_peek;
  if (
    !isPlainObject(edge) ||
    Object.keys(edge).length !== 2 ||
    !("peek" in edge) ||
    !("wave" in edge)
  ) {
    errors.push("stateMapping.edge_peek must cover peek and wave");
  } else {
    for (const ek of ["peek", "wave"] as const) {
      if (typeof edge[ek] !== "string" || !clipIds.has(edge[ek])) {
        errors.push(
          `stateMapping.edge_peek.${ek} references missing clip '${String(edge[ek])}'`,
        );
      }
    }
  }

  return errors;
}

export function parseAndValidateManifest(
  raw: unknown,
  options: ValidateManifestOptions = {},
): AssetPackManifest {
  const errors = validateManifest(raw, options);
  if (errors.length > 0) {
    throw new ManifestValidationError(errors);
  }
  return raw as AssetPackManifest;
}

export function createFallbackStaticManifest(
  fallbackIdlePath = "fallback/idle_placeholder.png",
): AssetPackManifest {
  validateSafeRelativePath(fallbackIdlePath);
  const loopingSet = new Set<string>([
    "idle",
    "move_step",
    "whisper_daydream",
    "whisper_screen",
    "act_nap",
    "act_code",
    "act_note",
    "drag",
    "work_think",
    "work_tool",
    "work_wait",
    "bal_frown",
    "bal_zero",
    "play_pet_cat",
  ]);
  const clips: Record<string, ClipSpec> = {};
  for (const clipId of CORE_24_CLIPS) {
    const spec: ClipSpec = {
      files: [fallbackIdlePath],
      fps: 12,
      renderScale: 1.0,
      renderOffsetY: 0,
      loop: loopingSet.has(clipId),
      tier: "core",
    };
    if (clipId === "act_nap") {
      spec.segments = {
        start: { clip: "act_yawn" },
        loop: { clip: "act_nap" },
      };
    } else if (clipId === "work_think") {
      spec.segments = {
        loop: { clip: "work_think" },
        end: { clip: "work_result" },
      };
    }
    clips[clipId] = spec;
  }

  const manifest: AssetPackManifest = {
    schemaVersion: 1,
    packId: "fallback_static",
    displayName: "Fallback Static Placeholder",
    assetKind: "static",
    tier: "static",
    frameW: 256,
    frameH: 256,
    fallbackIdle: fallbackIdlePath,
    sounds: {
      alert: "sounds/alert.wav",
      bonk: "sounds/bonk.wav",
      hiss: "sounds/hiss.wav",
      land: "sounds/land.wav",
      nom: "sounds/nom.wav",
      nya: "sounds/nya.wav",
      palm: "sounds/palm.wav",
    },
    stateMapping: {
      activity_mode: {
        活跃: { primary: "idle", fallbacks: ["move_step"] },
        摸鱼: { primary: "whisper_daydream", fallbacks: ["play_pet_cat"] },
        犯困: { primary: "act_yawn", fallbacks: ["act_nap"] },
        休眠: { primary: "act_nap", fallbacks: ["act_yawn"] },
      },
      affect_flavors: {
        joy_smug: { primary: "click_happy", fallbacks: [], sound: "nya" },
        warm_cozy: { primary: "play_pet_cat", fallbacks: [], sound: "nya" },
        flustered: { primary: "click_shy", fallbacks: [] },
        excited: { primary: "act_spin", fallbacks: [] },
        hurt_chain: { primary: "bal_frown", fallbacks: [] },
        angry: { primary: "play_gamer_rage", fallbacks: [], sound: "hiss" },
        worried: { primary: "work_wait", fallbacks: [], sound: "alert" },
        down_guilty: { primary: "bal_zero", fallbacks: ["bal_frown"] },
      },
      feed: {
        default: "eat_token",
        snack: "eat_snack",
        sound: "nom",
        keywords: {
          小鱼干: "eat_token",
          零食: "eat_snack",
          火锅: "eat_snack",
          冰淇淋: "eat_snack",
          拉面: "eat_snack",
          糖葫芦: "eat_snack",
          西瓜: "eat_snack",
          星光: "eat_token",
          token: "eat_token",
        },
      },
      touch: {
        drag: "drag",
        tap: "click_wave",
        double_tap: "click_happy",
        stroke: "click_tickle",
        landSound: "land",
        zones: {
          head: { clip: "click_wave", sound: "palm" },
          cheek: { clip: "click_shy", sound: "nya" },
          body: { clip: "click_tickle", sound: "bonk" },
        },
      },
      background_glint: {
        think: "work_think",
        tool: "work_tool",
        note: "act_note",
        code: "act_code",
        result: "work_result",
      },
      edge_peek: {
        peek: "whisper_screen",
        wave: "click_wave",
      },
    },
    clips,
  };
  return parseAndValidateManifest(manifest);
}
