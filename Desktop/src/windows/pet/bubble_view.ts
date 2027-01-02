import type { DesktopStateSnapshot } from "../../types";
import {
  PetDialoguePicker,
  computeTypewriterStepMs,
  type PetDialogueCategory,
} from "./pet_dialogues";

const BUBBLE_DISPLAY_MS = 4200;
const AMBIENT_BUBBLE_MIN_MS = 180_000;
const AMBIENT_BUBBLE_MAX_MS = 300_000;

const LOCAL_BUBBLE_COOLDOWN_MS: Partial<Record<PetDialogueCategory, number>> = {
  tap_head: 1600,
  tap_cheek: 1600,
  tap_body: 1600,
  double_tap: 1800,
  stroke: 4500,
  drag: 3500,
  land: 3500,
  dock_snap: 2500,
  dock_peek: 14_000,
  stroll_start: 20_000,
  stroll_bounce: 12_000,
};

export type HakimiBubbleTone =
  | ""
  | "work"
  | "permission"
  | "question"
  | "success"
  | "error"
  | "egg";

export interface PetBubbleControllerOptions {
  stageHeight: number;
  isDisposed(): boolean;
  getSnapshot(): DesktopStateSnapshot | null;
  getHeadAnchorY(): number;
  isAutoBubbleSuppressed(): boolean;
  isInteractionBusy(): boolean;
}

export interface PetBubbleController {
  readonly element: HTMLDivElement;
  show(text: string, explicitTone?: HakimiBubbleTone, durationMs?: number): void;
  hide(): void;
  isVisible(): boolean;
  containsTarget(target: Node): boolean;
  triggerLocalDialogue(
    category: PetDialogueCategory,
    options?: {
      tone?: HakimiBubbleTone;
      durationMs?: number;
      automatic?: boolean;
    },
  ): boolean;
  startAmbientSchedule(): void;
  dispose(): void;
}

export function resolveBubbleTone(
  snapshot: DesktopStateSnapshot | null,
): HakimiBubbleTone {
  if (!snapshot) {
    return "";
  }
  if (snapshot.pending_approval_count > 0) {
    return "permission";
  }
  if (snapshot.background_glint !== "none") {
    return "work";
  }
  if (snapshot.affect.dominant_polarity === "positive") {
    return "success";
  }
  if (snapshot.affect.dominant_polarity === "negative") {
    return "error";
  }
  if (snapshot.affect.dominant_polarity === "mixed") {
    return "question";
  }
  return "";
}

export function createPetBubbleController(
  opts: PetBubbleControllerOptions,
): PetBubbleController {
  const dialoguePicker = new PetDialoguePicker();
  const lastLocalBubbleByCat = new Map<PetDialogueCategory, number>();

  let bubbleTimer: ReturnType<typeof setTimeout> | null = null;
  let bubbleTypeTimer: ReturnType<typeof setInterval> | null = null;
  let bubbleScrollTimer: ReturnType<typeof setTimeout> | null = null;
  let bubbleScrollRaf: number | null = null;
  let ambientBubbleTimer: ReturnType<typeof setTimeout> | null = null;

  const bubbleEl = document.createElement("div");
  bubbleEl.className = "pet-bubble";
  bubbleEl.setAttribute("role", "status");
  const bubbleDot = document.createElement("span");
  bubbleDot.className = "pet-bubble-dot";
  const bubbleViewport = document.createElement("div");
  bubbleViewport.className = "pet-bubble-viewport";
  const bubbleText = document.createElement("span");
  bubbleText.className = "pet-bubble-text";
  bubbleViewport.append(bubbleText);
  bubbleEl.append(bubbleDot, bubbleViewport);

  function clearBubbleTimers(): void {
    if (bubbleTypeTimer !== null) {
      globalThis.clearInterval(bubbleTypeTimer);
      bubbleTypeTimer = null;
    }
    if (bubbleTimer !== null) {
      globalThis.clearTimeout(bubbleTimer);
      bubbleTimer = null;
    }
    if (bubbleScrollTimer !== null) {
      globalThis.clearTimeout(bubbleScrollTimer);
      bubbleScrollTimer = null;
    }
    if (bubbleScrollRaf !== null && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(bubbleScrollRaf);
      bubbleScrollRaf = null;
    }
    bubbleEl.classList.remove("is-typing");
  }

  function hide(): void {
    clearBubbleTimers();
    bubbleEl.classList.remove("is-visible");
    bubbleViewport.classList.remove("is-scrolling");
    delete bubbleEl.dataset.tone;
  }

  function scheduleBubbleMarqueeAndHide(durationMs: number): void {
    if (opts.isDisposed() || !bubbleEl.classList.contains("is-visible")) {
      return;
    }
    if (durationMs > 0) {
      bubbleTimer = globalThis.setTimeout(() => {
        if (!opts.isDisposed()) {
          hide();
        }
      }, durationMs);
    }

    if (typeof requestAnimationFrame === "function") {
      bubbleScrollRaf = requestAnimationFrame(() => {
        bubbleScrollRaf = null;
        if (opts.isDisposed() || !bubbleEl.classList.contains("is-visible")) {
          return;
        }
        const overflow = Math.ceil(
          (bubbleText.scrollHeight ?? 0) - (bubbleViewport.clientHeight ?? 0),
        );
        if (overflow <= 2) {
          return;
        }
        bubbleViewport.classList.add("is-scrolling");
        const leadMs = 1100;
        const scrollMs = Math.max(
          1200,
          Math.min(7500, Math.round((overflow / 22) * 1000)),
        );
        const tailMs = 1500;
        if (durationMs > 0) {
          const totalMs = Math.max(durationMs, leadMs + scrollMs + tailMs + 250);
          if (bubbleTimer !== null) {
            globalThis.clearTimeout(bubbleTimer);
          }
          bubbleTimer = globalThis.setTimeout(() => {
            if (!opts.isDisposed()) {
              hide();
            }
          }, totalMs);
        }
        bubbleScrollTimer = globalThis.setTimeout(() => {
          bubbleScrollTimer = null;
          if (opts.isDisposed() || !bubbleEl.classList.contains("is-visible")) {
            return;
          }
          if (bubbleText.style) {
            bubbleText.style.transition = `transform ${scrollMs}ms linear`;
            bubbleText.style.transform = `translate3d(0, ${-overflow}px, 0)`;
          }
        }, leadMs);
      });
    }
  }

  function show(
    text: string,
    explicitTone?: HakimiBubbleTone,
    durationMs: number = BUBBLE_DISPLAY_MS,
  ): void {
    if (opts.isDisposed()) {
      return;
    }
    const cleaned = text.trim();
    if (!cleaned) {
      hide();
      return;
    }
    clearBubbleTimers();

    bubbleViewport.classList.remove("is-scrolling");
    if (bubbleText.style) {
      bubbleText.style.transition = "none";
      bubbleText.style.transform = "translate3d(0, 0, 0)";
    }

    const tone =
      explicitTone !== undefined
        ? explicitTone
        : resolveBubbleTone(opts.getSnapshot());
    if (tone) {
      bubbleEl.dataset.tone = tone;
    } else {
      delete bubbleEl.dataset.tone;
    }
    const headTopY = opts.getHeadAnchorY();
    const bubbleBottomPx = Math.max(
      140,
      Math.min(opts.stageHeight - 46, opts.stageHeight - headTopY + 10),
    );
    if (bubbleEl.style) {
      bubbleEl.style.bottom = `${bubbleBottomPx}px`;
    }
    bubbleEl.classList.add("is-visible");

    const chars = Array.from(cleaned);
    if (chars.length <= 1) {
      bubbleText.textContent = cleaned;
      scheduleBubbleMarqueeAndHide(durationMs);
      return;
    }

    const stepMs = computeTypewriterStepMs(chars.length);
    let idx = 1;
    bubbleText.textContent = chars[0] ?? "";
    bubbleEl.classList.add("is-typing");

    bubbleTypeTimer = globalThis.setInterval(() => {
      if (opts.isDisposed()) {
        clearBubbleTimers();
        return;
      }
      idx += 1;
      if (idx >= chars.length) {
        bubbleText.textContent = cleaned;
        if (bubbleTypeTimer !== null) {
          globalThis.clearInterval(bubbleTypeTimer);
          bubbleTypeTimer = null;
        }
        bubbleEl.classList.remove("is-typing");
        scheduleBubbleMarqueeAndHide(durationMs);
        return;
      }
      bubbleText.textContent = chars.slice(0, idx).join("");
    }, stepMs);
  }

  function triggerLocalDialogue(
    category: PetDialogueCategory,
    options: {
      tone?: HakimiBubbleTone;
      durationMs?: number;
      automatic?: boolean;
    } = {},
  ): boolean {
    if (opts.isDisposed()) {
      return false;
    }
    if (options.automatic && opts.isAutoBubbleSuppressed()) {
      return false;
    }
    const now = Date.now();
    const cooldown = LOCAL_BUBBLE_COOLDOWN_MS[category] ?? 0;
    const lastAt = lastLocalBubbleByCat.get(category) ?? -Infinity;
    if (cooldown > 0 && now - lastAt < cooldown) {
      return false;
    }
    const line = dialoguePicker.pick(category);
    if (!line) {
      return false;
    }
    lastLocalBubbleByCat.set(category, now);
    show(line, options.tone, options.durationMs ?? 3600);
    return true;
  }

  function startAmbientSchedule(): void {
    if (ambientBubbleTimer !== null) {
      globalThis.clearTimeout(ambientBubbleTimer);
      ambientBubbleTimer = null;
    }
    if (opts.isDisposed()) {
      return;
    }
    const delayMs =
      AMBIENT_BUBBLE_MIN_MS +
      Math.round(Math.random() * (AMBIENT_BUBBLE_MAX_MS - AMBIENT_BUBBLE_MIN_MS));
    ambientBubbleTimer = globalThis.setTimeout(() => {
      ambientBubbleTimer = null;
      if (opts.isDisposed()) {
        return;
      }
      if (!bubbleEl.classList.contains("is-visible") && !opts.isInteractionBusy()) {
        triggerLocalDialogue("ambient", { automatic: true, durationMs: 4200 });
      }
      startAmbientSchedule();
    }, delayMs);
  }

  const onBubbleClick = (): void => {
    if (!opts.isDisposed()) {
      hide();
    }
  };
  bubbleEl.addEventListener("click", onBubbleClick);

  return {
    element: bubbleEl,
    show,
    hide,
    isVisible: () => bubbleEl.classList.contains("is-visible"),
    containsTarget: (target: Node) => bubbleEl.contains(target),
    triggerLocalDialogue,
    startAmbientSchedule,
    dispose() {
      if (ambientBubbleTimer !== null) {
        globalThis.clearTimeout(ambientBubbleTimer);
        ambientBubbleTimer = null;
      }
      clearBubbleTimers();
      bubbleEl.removeEventListener("click", onBubbleClick);
    },
  };
}
