import { describe, expect, it, vi } from "vitest";
import { DesktopIpcClient, type IpcTransport } from "../src/bridge/tauri_ipc";
import type { BitmapDecodeClient } from "../src/renderer/decode_client";
import type { PetRenderer } from "../src/renderer/interface";
import type { CloseableBitmap } from "../src/renderer/lru_cache";
import { SpriteCanvasRenderer } from "../src/renderer/sprite_renderer";
import {
  CORE_24_CLIPS,
  createDefaultDesktopPrefs,
  createDefaultPowerGuardState,
  createFallbackStaticManifest,
  type AssetPackBundle,
  type AssetPackManifest,
} from "../src/types";
import { mountPetWindow } from "../src/windows/pet/pet_view";

function makeDeferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeFakeBitmap(): CloseableBitmap & { closeSpy: ReturnType<typeof vi.fn> } {
  const closeSpy = vi.fn();
  return {
    width: 600,
    height: 400,
    closeSpy,
    close: closeSpy,
  };
}

function makePackBundle(packId: string, baseUrl: string): AssetPackBundle {
  const base = createFallbackStaticManifest("sprites/idle.png");
  const clips: AssetPackManifest["clips"] = {};
  for (const clipId of CORE_24_CLIPS) {
    clips[clipId] = {
      ...base.clips[clipId],
      files: [`clips/${clipId}/sheet_000.webp`],
      spritesheet: {
        cols: 4,
        rows: 2,
        frameCount: 6,
        frameW: 600,
        frameH: 400,
      },
    };
  }
  return {
    pack_id: packId,
    asset_base_url: baseUrl,
    is_fallback_static: false,
    manifest: {
      ...base,
      packId,
      assetKind: "spritesheet",
      clips,
    },
  };
}

function makeStubCanvas(): HTMLCanvasElement {
  return {
    width: 0,
    height: 0,
    style: { width: "", height: "" },
    getContext: () => null,
  } as unknown as HTMLCanvasElement;
}

describe("SpriteCanvasRenderer pack switch bitmap lifecycle", () => {
  it("closes stale in-flight pack A bitmaps and keeps pack B cache clean after loadPack(packB)", async () => {
    const deferredByUrl = new Map<string, ReturnType<typeof makeDeferred<CloseableBitmap>>>();
    const decodeClient: BitmapDecodeClient = {
      decode: vi.fn((url: string) => {
        const d = makeDeferred<CloseableBitmap>();
        deferredByUrl.set(url, d);
        return d.promise;
      }),
      dispose: vi.fn(),
    };

    const renderer = new SpriteCanvasRenderer();
    await renderer.init({
      stageCanvas: makeStubCanvas(),
      contactCanvas: makeStubCanvas(),
      hitCanvas: makeStubCanvas(),
      width: 340,
      height: 380,
      decodeClient,
    });

    const packA = makePackBundle("pack_a", "./assets/packs/pack_a");
    const packB = makePackBundle("pack_b", "./assets/packs/pack_b");

    // Start loading pack A (decodes are still in-flight)
    await renderer.loadPack(packA);
    const packAIdleSheet = "./assets/packs/pack_a/clips/idle/sheet_000.webp";
    const packAFallback = "./assets/packs/pack_a/sprites/idle.png";
    expect(deferredByUrl.has(packAIdleSheet)).toBe(true);
    expect(deferredByUrl.has(packAFallback)).toBe(true);

    // Switch immediately to pack B before pack A finishes decoding
    await renderer.loadPack(packB);
    const packBIdleSheet = "./assets/packs/pack_b/clips/idle/sheet_000.webp";
    const packBFallback = "./assets/packs/pack_b/sprites/idle.png";
    expect(deferredByUrl.has(packBIdleSheet)).toBe(true);
    expect(deferredByUrl.has(packBFallback)).toBe(true);

    // Now stale pack A decodes finally resolve -> MUST call bitmap.close() and NOT enter cache
    const staleSheetBitmap = makeFakeBitmap();
    const staleFallbackBitmap = makeFakeBitmap();
    deferredByUrl.get(packAIdleSheet)!.resolve(staleSheetBitmap);
    deferredByUrl.get(packAFallback)!.resolve(staleFallbackBitmap);
    await Promise.resolve();
    await Promise.resolve();

    expect(staleSheetBitmap.closeSpy).toHaveBeenCalledTimes(1);
    expect(staleFallbackBitmap.closeSpy).toHaveBeenCalledTimes(1);
    expect(renderer.getMetrics().cacheSize).toBe(0);

    // Pack B decodes resolve cleanly and populate pack B's cache
    const freshSheetBitmap = makeFakeBitmap();
    const freshFallbackBitmap = makeFakeBitmap();
    deferredByUrl.get(packBIdleSheet)!.resolve(freshSheetBitmap);
    deferredByUrl.get(packBFallback)!.resolve(freshFallbackBitmap);
    await Promise.resolve();
    await Promise.resolve();

    expect(freshSheetBitmap.closeSpy).not.toHaveBeenCalled();
    expect(freshFallbackBitmap.closeSpy).not.toHaveBeenCalled();
    expect(renderer.getMetrics().cacheSize).toBe(2);

    renderer.dispose();
    expect(freshSheetBitmap.closeSpy).toHaveBeenCalledTimes(1);
    expect(freshFallbackBitmap.closeSpy).toHaveBeenCalledTimes(1);
  });

  it("sets video.crossOrigin='anonymous' before src and falls back to center hit box if getImageData throws", async () => {
    const propOrder: string[] = [];
    const createdVideos: Array<{ crossOrigin: string; src: string }> = [];
    const originalDoc = globalThis.document;
    (globalThis as unknown as { document: unknown }).document = {
      createElement: (tag: string) => {
        if (tag === "video") {
          let crossOriginVal = "";
          let srcVal = "";
          const vid = {
            get crossOrigin() {
              return crossOriginVal;
            },
            set crossOrigin(v: string) {
              propOrder.push(`crossOrigin=${v}`);
              crossOriginVal = v;
            },
            get src() {
              return srcVal;
            },
            set src(v: string) {
              propOrder.push(`src=${v}`);
              srcVal = v;
            },
            muted: false,
            playsInline: false,
            loop: false,
            preload: "",
            paused: true,
            readyState: 0,
            play: vi.fn(async () => {}),
            pause: vi.fn(),
            removeAttribute: vi.fn(),
            load: vi.fn(),
          };
          createdVideos.push(vid);
          return vid;
        }
        return makeStubCanvas();
      },
    };

    try {
      const throwingHitCanvas = {
        width: 340,
        height: 380,
        style: { width: "", height: "" },
        getContext: () => ({
          getImageData: () => {
            throw new Error("SecurityError: tainted canvas");
          },
        }),
      } as unknown as HTMLCanvasElement;

      const renderer = new SpriteCanvasRenderer();
      await renderer.init({
        stageCanvas: makeStubCanvas(),
        contactCanvas: makeStubCanvas(),
        hitCanvas: throwingHitCanvas,
        width: 340,
        height: 380,
      });

      const base = createFallbackStaticManifest("idle.png");
      const webmClips: AssetPackManifest["clips"] = {};
      for (const clipId of CORE_24_CLIPS) {
        webmClips[clipId] = {
          ...base.clips[clipId],
          files: [`clips/${clipId}.webm`],
        };
      }
      await renderer.loadPack({
        pack_id: "catgirl_default",
        asset_base_url: "https://asset.localhost/D%3A/packs/catgirl_default",
        is_fallback_static: false,
        manifest: {
          ...base,
          packId: "catgirl_default",
          assetKind: "webm",
          clips: webmClips,
        },
      });

      expect(createdVideos.length).toBeGreaterThan(0);
      expect(createdVideos[0].crossOrigin).toBe("anonymous");
      expect(propOrder[0]).toBe("crossOrigin=anonymous");
      expect(propOrder[1]).toContain("src=https://asset.localhost/");

      // Center body falls back to opaque (255) instead of locking click-through to 0
      expect(renderer.sampleHitAlpha(170, 220)).toBe(255);
      // Outer transparent corner remains click-through (0)
      expect(renderer.sampleHitAlpha(10, 10)).toBe(0);
      // Out-of-bounds remains 0
      expect(renderer.sampleHitAlpha(-1, 200)).toBe(0);

      renderer.dispose();
    } finally {
      (globalThis as unknown as { document: unknown }).document = originalDoc;
    }
  });
});

describe("mountPetWindow mid-init abort safety", () => {
  it("disposes renderer cleanly and skips syncStore.start() when aborted mid-init", async () => {
    const createStubElement = () => {
      const el = {
        className: "",
        dataset: {} as Record<string, string>,
        title: "",
        textContent: "",
        type: "",
        innerHTML: "",
        classList: {
          add: vi.fn(),
          remove: vi.fn(),
          toggle: vi.fn(),
        },
        setAttribute: vi.fn(),
        querySelector: vi.fn(() => ({ textContent: "" })),
        append: vi.fn(),
        replaceChildren: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        contains: vi.fn(() => false),
        getBoundingClientRect: () => ({ left: 0, top: 0, width: 340, height: 380 }),
      };
      return el;
    };

    const originalDoc = globalThis.document;
    (globalThis as unknown as { document: unknown }).document = {
      documentElement: {
        setAttribute: vi.fn(),
        removeAttribute: vi.fn(),
      },
      createElement: () => createStubElement(),
    };

    try {
      const prefsDeferred = makeDeferred<ReturnType<typeof createDefaultDesktopPrefs>>();
      const invokeSpy = vi.fn((command: string) => {
        if (command === "prefs_load") {
          return prefsDeferred.promise;
        }
        if (command === "power_get_guard_state") {
          return Promise.resolve(createDefaultPowerGuardState());
        }
        return Promise.resolve(undefined);
      });
      const listenSpy = vi.fn(async () => () => {});
      const transport: IpcTransport = {
        invoke: invokeSpy as IpcTransport["invoke"],
        listen: listenSpy as IpcTransport["listen"],
      };
      const ipc = new DesktopIpcClient(transport);

      const rendererDispose = vi.fn();
      const rendererLoadPack = vi.fn(async () => {});
      const fakeRenderer: PetRenderer = {
        kind: "sprite",
        init: vi.fn(async () => {}),
        loadPack: rendererLoadPack,
        applySnapshot: vi.fn(),
        triggerClip: vi.fn(),
        triggerFeed: vi.fn(),
        triggerTouch: vi.fn(),
        triggerDrag: vi.fn(),
        setEdgeDock: vi.fn(),
        setPaused: vi.fn(),
        setNightDim: vi.fn(),
        applyImpulse: vi.fn(),
        sampleHitAlpha: vi.fn(() => 0),
        getMetrics: vi.fn(() => ({
          fps: 60,
          currentClipId: "idle",
          currentStage: "loop" as const,
          assetKind: "static" as const,
          cacheSize: 0,
          cacheCapacity: 24,
          paused: false,
          nightDim: false,
        })),
        dispose: rendererDispose,
      };

      const abortController = new AbortController();
      const container = createStubElement() as unknown as HTMLElement;
      const mountPromise = mountPetWindow(
        container,
        ipc,
        fakeRenderer,
        abortController.signal,
      );

      // Wait a microtask so renderer.init completes and prefsLoad() is pending
      await Promise.resolve();
      await Promise.resolve();

      // Abort mid-init while prefsLoad() is still pending
      abortController.abort();
      prefsDeferred.resolve(createDefaultDesktopPrefs());

      const handle = await mountPromise;
      handle.dispose();

      // Renderer disposed once, and post-abort setup (loadPack, listeners, bridgeGetState) never ran
      expect(rendererDispose).toHaveBeenCalledTimes(1);
      expect(rendererLoadPack).not.toHaveBeenCalled();
      expect(listenSpy).not.toHaveBeenCalled();
      expect(invokeSpy).not.toHaveBeenCalledWith("bridge_get_state", undefined);
      expect(invokeSpy).not.toHaveBeenCalledWith("power_get_guard_state", undefined);
    } finally {
      (globalThis as unknown as { document: unknown }).document = originalDoc;
    }
  });
});
