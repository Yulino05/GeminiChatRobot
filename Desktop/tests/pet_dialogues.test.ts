import { describe, expect, it, vi } from "vitest";
import {
  DesktopIpcClient,
  TAURI_EVENTS,
  createOfflineMockSnapshot,
  type IpcTransport,
} from "../src/bridge";
import type { PetRenderer } from "../src/renderer/interface";
import {
  createDefaultDesktopPrefs,
  createDefaultPowerGuardState,
  createFallbackStaticManifest,
  type DesktopEventEnvelope,
} from "../src/types";
import {
  PetDialoguePicker,
  computeTypewriterStepMs,
  resolveDayPeriod,
  type PetDialogueCategory,
} from "../src/windows/pet/pet_dialogues";
import { mountPetWindow } from "../src/windows/pet/pet_view";

const ALL_CATEGORIES: readonly PetDialogueCategory[] = [
  "tap_head",
  "tap_cheek",
  "tap_body",
  "double_tap",
  "stroke",
  "drag",
  "land",
  "dock_snap",
  "dock_peek",
  "feed_ok",
  "feed_stuffed",
  "stroll_start",
  "stroll_bounce",
  "ambient",
];

interface FakeElement {
  tagName: string;
  className: string;
  textContent: string;
  title: string;
  type: string;
  dataset: Record<string, string>;
  style: Record<string, string>;
  scrollHeight: number;
  clientHeight: number;
  children: FakeElement[];
  classList: {
    add: (c: string) => void;
    remove: (c: string) => void;
    toggle: (c: string, force?: boolean) => void;
    contains: (c: string) => boolean;
  };
  setAttribute: (name: string, val: string) => void;
  getBoundingClientRect: () => { left: number; top: number; width: number; height: number };
  append: (...nodes: FakeElement[]) => void;
  replaceChildren: (...nodes: FakeElement[]) => void;
  contains: (node: unknown) => boolean;
  addEventListener: (type: string, fn: (ev: unknown) => void) => void;
  removeEventListener: (type: string, fn: (ev: unknown) => void) => void;
  dispatch: (type: string, ev?: unknown) => void;
  findByClass: (cls: string) => FakeElement | null;
}

function makeFakeElement(tag: string): FakeElement {
  const listeners = new Map<string, Set<(ev: unknown) => void>>();
  const classes = new Set<string>();
  const children: FakeElement[] = [];
  const el: FakeElement = {
    tagName: tag.toUpperCase(),
    className: "",
    textContent: "",
    title: "",
    type: "",
    dataset: {},
    style: {},
    scrollHeight: 20,
    clientHeight: 20,
    children,
    classList: {
      add: (c: string) => {
        classes.add(c);
      },
      remove: (c: string) => {
        classes.delete(c);
      },
      toggle: (c: string, force?: boolean) => {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c);
          else classes.add(c);
        } else if (force) {
          classes.add(c);
        } else {
          classes.delete(c);
        }
      },
      contains: (c: string) => classes.has(c),
    },
    setAttribute: () => {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 432, height: 344 }),
    append: (...nodes: FakeElement[]) => {
      children.push(...nodes);
    },
    replaceChildren: (...nodes: FakeElement[]) => {
      children.length = 0;
      children.push(...nodes);
    },
    contains: (node: unknown) => node === el || children.includes(node as FakeElement),
    addEventListener: (type: string, fn: (ev: unknown) => void) => {
      let set = listeners.get(type);
      if (!set) {
        set = new Set();
        listeners.set(type, set);
      }
      set.add(fn);
    },
    removeEventListener: (type: string, fn: (ev: unknown) => void) => {
      listeners.get(type)?.delete(fn);
    },
    dispatch: (type: string, ev: unknown = {}) => {
      for (const fn of listeners.get(type) ?? []) {
        fn(ev);
      }
    },
    findByClass: (cls: string): FakeElement | null => {
      if (el.className.split(/\s+/).includes(cls) || classes.has(cls)) {
        return el;
      }
      for (const child of children) {
        const hit = child.findByClass(cls);
        if (hit) return hit;
      }
      return null;
    },
  };
  return el;
}

describe("PetDialoguePicker & typewriter bubble", () => {
  it("provides non-empty original lines for every scene and avoids immediate repeats", () => {
    const picker = new PetDialoguePicker({ historyLimit: 3, rng: () => 0 });
    for (const cat of ALL_CATEGORIES) {
      const a = picker.pick(cat, new Date(2027, 0, 1, 9, 0));
      const b = picker.pick(cat, new Date(2027, 0, 1, 9, 0));
      expect(a.trim().length).toBeGreaterThan(2);
      expect(b.trim().length).toBeGreaterThan(2);
      expect(b).not.toBe(a);
    }

    expect(resolveDayPeriod(new Date(2027, 0, 1, 8, 0))).toBe("morning");
    expect(resolveDayPeriod(new Date(2027, 0, 1, 14, 0))).toBe("afternoon");
    expect(resolveDayPeriod(new Date(2027, 0, 1, 20, 0))).toBe("evening");
    expect(resolveDayPeriod(new Date(2027, 0, 1, 1, 0))).toBe("late_night");
    expect(computeTypewriterStepMs(10)).toBeGreaterThanOrEqual(30);
    expect(computeTypewriterStepMs(10)).toBeLessThanOrEqual(38);
    expect(computeTypewriterStepMs(120)).toBeLessThan(computeTypewriterStepMs(10));
  });

  it("reveals bubble text progressively, overrides cleanly without mixing, respects DND/sleep gates, and cleans up timers", async () => {
    vi.useFakeTimers();
    const origDoc = globalThis.document;
    const origWin = globalThis.window;

    const emitBubbleRef: { fn: ((payload: DesktopEventEnvelope) => void) | null } = {
      fn: null,
    };
    const emitPowerRef: { fn: ((payload: unknown) => void) | null } = {
      fn: null,
    };
    const listeners = new Map<string, (payload: unknown) => void>();

    const fakeDoc = {
      documentElement: {
        setAttribute: () => {},
        removeAttribute: () => {},
      },
      createElement: (tag: string) => makeFakeElement(tag),
    };
    const fakeWin: Record<string, unknown> = {};

    (globalThis as unknown as { document: unknown }).document = fakeDoc;
    (globalThis as unknown as { window: unknown }).window = fakeWin;

    try {
      const transport: IpcTransport = {
        invoke: async <T>(cmd: string): Promise<T> => {
          if (cmd === "prefs_load") {
            return createDefaultDesktopPrefs() as unknown as T;
          }
          if (cmd === "power_get_guard_state") {
            return createDefaultPowerGuardState() as unknown as T;
          }
          if (cmd === "asset_read_pack_manifest") {
            return {
              pack_id: "fallback_static",
              asset_base_url: "./assets",
              is_fallback_static: true,
              manifest: createFallbackStaticManifest(),
            } as unknown as T;
          }
          if (cmd === "bridge_status") {
            return { connected: true, last_event_id: 10 } as unknown as T;
          }
          if (cmd === "bridge_get_state") {
            return createOfflineMockSnapshot({
              boot_id: "boot-1",
              event_seq: 10,
            }) as unknown as T;
          }
          return {} as T;
        },
        listen: async <T>(event: string, handler: (payload: T) => void) => {
          listeners.set(event, handler as (payload: unknown) => void);
          if (event === TAURI_EVENTS.BRIDGE_EVENT) {
            emitBubbleRef.fn = handler as unknown as (payload: DesktopEventEnvelope) => void;
          }
          if (event === TAURI_EVENTS.POWER_STATE) {
            emitPowerRef.fn = handler as (payload: unknown) => void;
          }
          return () => {
            listeners.delete(event);
          };
        },
      };

      const stubRenderer: PetRenderer = {
        kind: "sprite",
        init: async () => {},
        loadPack: async () => {},
        applySnapshot: () => {},
        triggerClip: () => {},
        triggerFeed: () => {},
        triggerTouch: () => {},
        triggerDrag: () => {},
        setEdgeDock: () => {},
        setPaused: () => {},
        setNightDim: () => {},
        applyImpulse: () => {},
        sampleHitAlpha: () => 255,
        getHeadAnchorY: () => 68,
        getMetrics: () => ({
          fps: 60,
          currentClipId: "idle",
          currentStage: "loop",
          assetKind: "static",
          cacheSize: 0,
          cacheCapacity: 10,
          paused: false,
          nightDim: false,
        }),
        dispose: () => {},
      };

      const container = makeFakeElement("div");
      const handle = await mountPetWindow(
        container as unknown as HTMLElement,
        new DesktopIpcClient(transport),
        stubRenderer,
      );

      const bubbleEl = container.findByClass("pet-bubble")!;
      const bubbleText = container.findByClass("pet-bubble-text")!;
      expect(bubbleEl).toBeTruthy();
      expect(bubbleText).toBeTruthy();

      // 1. Trigger a bubble via bridge event -> starts typing first char immediately
      emitBubbleRef.fn?.({
        protocol_version: 1,
        boot_id: "boot-1",
        event_seq: 11,
        type: "chat_bubble",
        ts: 1000,
        payload: { message_id: "m1", text: "你好主公喵", source: "chat" },
      });
      expect(bubbleEl.classList.contains("is-visible")).toBe(true);
      expect(bubbleEl.classList.contains("is-typing")).toBe(true);
      expect(bubbleText.textContent).toBe("你");

      // Advance 1 step -> progressive reveal
      vi.advanceTimersByTime(35);
      expect(bubbleText.textContent).toBe("你好");

      // 2. Override mid-typing -> old timer cleared, zero character interleaving
      emitBubbleRef.fn?.({
        protocol_version: 1,
        boot_id: "boot-1",
        event_seq: 12,
        type: "chat_bubble",
        ts: 1001,
        payload: { message_id: "m2", text: "新消息啦", source: "chat" },
      });
      expect(bubbleText.textContent).toBe("新");
      vi.advanceTimersByTime(300);
      expect(bubbleText.textContent).toBe("新消息啦");
      expect(bubbleEl.classList.contains("is-typing")).toBe(false);

      // 3. Enable DND -> automatic stroll bubble must stay silent
      bubbleEl.dispatch("click");
      expect(bubbleEl.classList.contains("is-visible")).toBe(false);
      emitPowerRef.fn?.({
        ...createDefaultPowerGuardState(),
        dnd_enabled: true,
      });
      const strollHook = fakeWin.__muaiNativeStroll as (
        active: boolean,
        facingLeft: boolean,
        bouncedSide: "left" | "right" | "top" | "bottom" | null,
      ) => void;
      strollHook(true, false, null);
      expect(bubbleEl.classList.contains("is-visible")).toBe(false);

      // 4. Disable DND -> automatic stroll bounce shows 0-token bubble with typewriter
      emitPowerRef.fn?.({
        ...createDefaultPowerGuardState(),
        dnd_enabled: false,
      });
      strollHook(true, true, "left");
      expect(bubbleEl.classList.contains("is-visible")).toBe(true);
      expect(bubbleEl.classList.contains("is-typing")).toBe(true);

      // 5. Cleanup clears active typing interval without throwing
      handle.dispose();
      const snapshotAfterDispose = bubbleText.textContent;
      vi.advanceTimersByTime(2000);
      expect(bubbleText.textContent).toBe(snapshotAfterDispose);
    } finally {
      vi.useRealTimers();
      (globalThis as unknown as { document: unknown }).document = origDoc;
      (globalThis as unknown as { window: unknown }).window = origWin;
    }
  });
});
