import { describe, expect, it } from "vitest";
import {
  CORE_24_CLIPS,
  ManifestValidationError,
  createFallbackStaticManifest,
  parseAndValidateManifest,
  validateSafeRelativePath,
  type AssetPackManifest,
} from "../src/types";

function makeValidSpritesheetManifest(): AssetPackManifest {
  const base = createFallbackStaticManifest("sprites/idle.png");
  const clips: AssetPackManifest["clips"] = {};
  for (const clipId of CORE_24_CLIPS) {
    clips[clipId] = {
      files: [`clips/${clipId}/sheet_000.webp`],
      fps: 12,
      renderScale: 1,
      renderOffsetY: 0,
      loop: base.clips[clipId].loop,
      tier: "core",
      spritesheet: {
        cols: 8,
        rows: 6,
        frameCount: 24,
        frameW: 600,
        frameH: 400,
      },
      ...(base.clips[clipId].segments
        ? { segments: base.clips[clipId].segments }
        : {}),
    };
  }
  return {
    ...base,
    packId: "catgirl_default",
    displayName: "Catgirl Default",
    assetKind: "spritesheet",
    tier: "core",
    frameW: 600,
    frameH: 400,
    clips,
  };
}

describe("manifest parsing and validation", () => {
  it("accepts built-in fallback static manifest and valid spritesheet manifest", () => {
    const staticManifest = createFallbackStaticManifest();
    expect(parseAndValidateManifest(staticManifest).packId).toBe(
      "fallback_static",
    );

    const spriteManifest = makeValidSpritesheetManifest();
    const parsed = parseAndValidateManifest(spriteManifest);
    expect(parsed.assetKind).toBe("spritesheet");
    expect(Object.keys(parsed.clips)).toHaveLength(24);
  });

  it("rejects invalid schemaVersion", () => {
    const manifest = makeValidSpritesheetManifest() as unknown as Record<
      string,
      unknown
    >;
    manifest.schemaVersion = 2;
    expect(() => parseAndValidateManifest(manifest)).toThrow(
      ManifestValidationError,
    );
  });

  it("rejects unsafe relative paths (traversal, backslash, drive letter, leading slash, control chars)", () => {
    const badPaths = [
      "../secret.png",
      "clips/../../evil.webp",
      "clips\\idle\\sheet_000.webp",
      "C:/Windows/System32/cmd.exe",
      "/etc/passwd",
      "clips/idle/sheet_000.webp\n",
      "",
    ];
    for (const bad of badPaths) {
      expect(() => validateSafeRelativePath(bad)).toThrow(
        ManifestValidationError,
      );
    }

    const manifest = makeValidSpritesheetManifest();
    manifest.fallbackIdle = "../outside/idle.png";
    expect(() => parseAndValidateManifest(manifest)).toThrow(
      ManifestValidationError,
    );
  });

  it("rejects manifests missing any Core 24 clip", () => {
    const manifest = makeValidSpritesheetManifest();
    delete manifest.clips.whisper_screen;
    expect(() => parseAndValidateManifest(manifest)).toThrow(
      ManifestValidationError,
    );
  });

  it("enforces spritesheet sheet-count consistency", () => {
    const manifest = makeValidSpritesheetManifest();
    // 8*6 = 48 frames per sheet -> 49 frames requires 2 files, not 1.
    manifest.clips.idle.spritesheet = {
      cols: 8,
      rows: 6,
      frameCount: 49,
      frameW: 600,
      frameH: 400,
    };
    manifest.clips.idle.files = ["clips/idle/sheet_000.webp"];
    expect(() => parseAndValidateManifest(manifest)).toThrow(
      ManifestValidationError,
    );

    manifest.clips.idle.files = [
      "clips/idle/sheet_000.webp",
      "clips/idle/sheet_001.webp",
    ];
    expect(parseAndValidateManifest(manifest).clips.idle.files).toHaveLength(2);
  });

  it("validates segment clip references and frame ranges", () => {
    const badRef = makeValidSpritesheetManifest();
    badRef.clips.act_nap.segments = {
      start: { clip: "nonexistent_clip" },
      loop: { clip: "act_nap" },
    };
    expect(() => parseAndValidateManifest(badRef)).toThrow(
      ManifestValidationError,
    );

    const badRange = makeValidSpritesheetManifest();
    badRange.clips.idle.segments = {
      start: { startFrame: 10, endFrame: 4 },
    };
    expect(() => parseAndValidateManifest(badRange)).toThrow(
      ManifestValidationError,
    );

    const outOfBoundsRange = makeValidSpritesheetManifest();
    outOfBoundsRange.clips.idle.segments = {
      loop: { startFrame: 0, endFrame: 24 }, // frameCount is 24 -> max index 23
    };
    expect(() => parseAndValidateManifest(outOfBoundsRange)).toThrow(
      ManifestValidationError,
    );

    const validRange = makeValidSpritesheetManifest();
    validRange.clips.idle.segments = {
      start: { startFrame: 0, endFrame: 3 },
      loop: { startFrame: 4, endFrame: 19 },
      end: { startFrame: 20, endFrame: 23 },
    };
    expect(parseAndValidateManifest(validRange).clips.idle.segments?.end).toEqual(
      { startFrame: 20, endFrame: 23 },
    );
  });
});
