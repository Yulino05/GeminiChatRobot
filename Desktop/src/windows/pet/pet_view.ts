import {
  DesktopIpcClient,
  DesktopSyncStore,
  formatPomodoroClock,
  getPomodoroRemainingSec,
  isPomodoroFocusActive,
  loadPomodoroState,
  pausePomodoroState,
  resumePomodoroState,
  savePomodoroState,
  stopPomodoroState,
  subscribePetWindowCue,
  subscribePomodoroState,
  tickPomodoroState,
  type PetWindowCuePayload,
  type PomodoroState,
  type UnlistenFn,
} from "../../bridge";
import {
  HIT_ALPHA_THRESHOLD,
  MEMORY_APPROVED_GIFT_ACTION,
  PetAudioPlayer,
  SpriteCanvasRenderer,
  getActiveHolidayMatch,
  getAmbientClipBubbleHint,
  matchChatKeywordAction,
  pickRandomPlayAction,
  resolveBudgetClip,
  type BudgetTierId,
  type PetRenderer,
} from "../../renderer";
import {
  createDefaultDesktopPrefs,
  createDefaultPowerGuardState,
  createFallbackStaticManifest,
  type DesktopPrefs,
  type DesktopStateSnapshot,
  type PowerGuardState,
} from "../../types";
import {
  PetGestureDetector,
  applyDocumentTheme,
  isNightHour,
  type StageBounds,
} from "./pet_controller";
import {
  PetDialoguePicker,
  computeTypewriterStepMs,
  type PetDialogueCategory,
} from "./pet_dialogues";

export const PET_STAGE_WIDTH = 432;
export const PET_STAGE_HEIGHT = 344;
const HIT_TEST_THROTTLE_MS = 28;
const HOVER_BRIDGE_GRACE_MS = 220;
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

type HakimiBubbleTone =
  | ""
  | "work"
  | "permission"
  | "question"
  | "success"
  | "error"
  | "egg";

interface NativePetHostHooks {
  __muaiNativeDragFrame?: (
    vx: number,
    vy: number,
    magnetSide: "left" | "right" | null,
  ) => void;
  __muaiNativeDragEnd?: (vx: number, vy: number) => void;
  __muaiNativeShakeDizzy?: () => void;
  __muaiNativeStroll?: (
    active: boolean,
    facingLeft: boolean,
    bouncedSide: "left" | "right" | "top" | "bottom" | null,
  ) => void;
}

const SVG_NS = "http://www.w3.org/2000/svg";

type ControlIconKind = "panel" | "dock" | "mute";

const CONTROL_ICON_FALLBACK: Record<ControlIconKind, string> = {
  panel: "☰",
  dock: "◧",
  mute: "♪",
};

const CONTROL_ICON_PATHS: Record<ControlIconKind, readonly string[]> = {
  panel: [
    "M5 7H19",
    "M5 12H19",
    "M5 17H19",
    "M9 5.2V8.8",
    "M15 10.2V13.8",
    "M10.5 15.2V18.8",
  ],
  dock: [
    "M4.5 6C4.5 5.2 5.2 4.5 6 4.5H18C18.8 4.5 19.5 5.2 19.5 6V18C19.5 18.8 18.8 19.5 18 19.5H6C5.2 19.5 4.5 18.8 4.5 18V6Z",
    "M14.5 4.5V19.5",
    "M11 9.5L8.5 12L11 14.5",
  ],
  mute: [
    "M5.5 9.5H9L13.8 5.8V18.2L9 14.5H5.5V9.5Z",
    "M16.8 9.2C17.8 10.3 18.3 11.1 18.3 12C18.3 12.9 17.8 13.7 16.8 14.8",
    "M18.8 7.2C20.3 8.6 21 10.2 21 12C21 13.8 20.3 15.4 18.8 16.8",
  ],
};

function createControlIcon(kind: ControlIconKind): Element {
  if (typeof document !== "undefined" && typeof document.createElementNS === "function") {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", "15");
    svg.setAttribute("height", "15");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.8");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("class", "pet-ctrl-svg");
    svg.setAttribute("aria-hidden", "true");
    for (const d of CONTROL_ICON_PATHS[kind]) {
      const path = document.createElementNS(SVG_NS, "path");
      path.setAttribute("d", d);
      svg.appendChild(path);
    }
    return svg;
  }
  const icon = document.createElement("span");
  icon.className = "pet-ctrl-icon";
  icon.setAttribute("aria-hidden", "true");
  icon.textContent = CONTROL_ICON_FALLBACK[kind];
  return icon;
}

export interface PetWindowHandle {
  dispose(): void;
}

export async function mountPetWindow(
  container: HTMLElement,
  ipc: DesktopIpcClient = new DesktopIpcClient(),
  renderer: PetRenderer = new SpriteCanvasRenderer(),
  signal?: AbortSignal,
): Promise<PetWindowHandle> {
  const audioPlayer = new PetAudioPlayer();
  const syncStore = new DesktopSyncStore(ipc);
  const gestureDetector = new PetGestureDetector();
  const dialoguePicker = new PetDialoguePicker();

  let prefs: DesktopPrefs = createDefaultDesktopPrefs();
  let powerState: PowerGuardState = createDefaultPowerGuardState();
  let currentSnapshot: DesktopStateSnapshot | null = null;
  let lastClickThrough: boolean | null = null;
  let lastHitCheckMs = 0;
  let hoverBridgeGraceUntil = 0;
  let bubbleTimer: ReturnType<typeof setTimeout> | null = null;
  let bubbleTypeTimer: ReturnType<typeof setInterval> | null = null;
  let bubbleScrollTimer: ReturnType<typeof setTimeout> | null = null;
  let bubbleScrollRaf: number | null = null;
  let ambientBubbleTimer: ReturnType<typeof setTimeout> | null = null;
  let holidayGreetTimer: ReturnType<typeof setTimeout> | null = null;
  let pomoTickTimer: ReturnType<typeof setInterval> | null = null;
  let tipTimer: ReturnType<typeof setTimeout> | null = null;
  let nightTimer: ReturnType<typeof setInterval> | null = null;
  let draggingWindow = false;
  let dragStartedAtMs = 0;
  let strollingActive = false;
  let pointerPressed = false;
  let activePointerId: number | null = null;
  let catHovered = false;
  let disposed = false;
  let holidayGreeted = false;
  let lastBudgetTier: BudgetTierId | null = null;
  let pomoState: PomodoroState = loadPomodoroState();
  let lastStartedPomoSessionId = pomoState.sessionId;
  let lastCompletedPomoSessionId =
    pomoState.status === "completed" ? pomoState.sessionId : "";
  const recentPlayClipIds: string[] = [];
  const lastLocalBubbleByCat = new Map<PetDialogueCategory, number>();

  let unsubSync: UnlistenFn | null = null;
  let unsubBubble: UnlistenFn | null = null;
  let unsubCue: UnlistenFn | null = null;
  let unsubPomo: UnlistenFn | null = null;
  let unlistenPower: UnlistenFn | null = null;
  let unlistenPrefs: UnlistenFn | null = null;

  const isDisposed = (): boolean => disposed || Boolean(signal?.aborted);

  const root = document.createElement("div");
  root.className = "pet-root";
  root.dataset.docked = "false";
  root.dataset.dockSide = "right";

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

  const glintBadge = document.createElement("button");
  glintBadge.type = "button";
  glintBadge.className = "pet-glint-badge";
  const glintDot = document.createElement("span");
  glintDot.className = "pet-glint-dot";
  const glintLabel = document.createElement("span");
  glintLabel.className = "pet-glint-label";
  glintBadge.append(glintDot, glintLabel);

  const ctrlTipEl = document.createElement("div");
  ctrlTipEl.className = "pet-ctrl-tip";
  ctrlTipEl.setAttribute("role", "tooltip");

  const controlsBar = document.createElement("div");
  controlsBar.className = "pet-controls";

  const panelBtn = document.createElement("button");
  panelBtn.type = "button";
  panelBtn.className = "pet-ctrl-btn";
  panelBtn.dataset.action = "panel";
  panelBtn.dataset.tip = "控制中心";
  panelBtn.setAttribute("aria-label", "打开控制中心");
  panelBtn.append(createControlIcon("panel"));
  const panelBadgeDot = document.createElement("span");
  panelBadgeDot.className = "pet-ctrl-dot";
  panelBtn.append(panelBadgeDot);

  const dockBtn = document.createElement("button");
  dockBtn.type = "button";
  dockBtn.className = "pet-ctrl-btn";
  dockBtn.dataset.action = "dock";
  dockBtn.dataset.tip = "贴边探头";
  dockBtn.setAttribute("aria-label", "切换侧边贴边探头");
  dockBtn.append(createControlIcon("dock"));

  const muteBtn = document.createElement("button");
  muteBtn.type = "button";
  muteBtn.className = "pet-ctrl-btn";
  muteBtn.dataset.action = "mute";
  muteBtn.dataset.tip = "静音";
  muteBtn.setAttribute("aria-label", "切换互动音效静音");
  muteBtn.append(createControlIcon("mute"));

  controlsBar.append(panelBtn, dockBtn, muteBtn);

  const stageWrap = document.createElement("div");
  stageWrap.className = "pet-stage-wrap";

  const contactCanvas = document.createElement("canvas");
  contactCanvas.className = "pet-canvas pet-canvas--contact";

  const stageCanvas = document.createElement("canvas");
  stageCanvas.className = "pet-canvas pet-canvas--stage";

  const fxCanvas = document.createElement("canvas");
  fxCanvas.className = "pet-canvas pet-canvas--fx";

  const hitCanvas = document.createElement("canvas");
  hitCanvas.className = "pet-canvas pet-canvas--hit";

  const pomoPill = document.createElement("button");
  pomoPill.type = "button";
  pomoPill.className = "pet-pomo-pill";
  pomoPill.title = "点击暂停/继续 · 右键停止番茄钟";
  const pomoDot = document.createElement("span");
  pomoDot.className = "pet-pomo-dot";
  const pomoClockEl = document.createElement("span");
  pomoClockEl.className = "pet-pomo-clock";
  pomoClockEl.textContent = "25:00";
  const pomoTagEl = document.createElement("span");
  pomoTagEl.className = "pet-pomo-tag";
  pomoPill.append(pomoDot, pomoClockEl, pomoTagEl);

  stageWrap.append(contactCanvas, stageCanvas, fxCanvas, hitCanvas);
  root.append(stageWrap, bubbleEl, glintBadge, pomoPill, ctrlTipEl, controlsBar);
  container.replaceChildren(root);

  const stageBounds: StageBounds = {
    left: 16,
    top: 54,
    width: PET_STAGE_WIDTH - 32,
    height: PET_STAGE_HEIGHT - 104,
  };

  function resolveBubbleTone(snapshot: DesktopStateSnapshot | null): HakimiBubbleTone {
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

  function hideBubble(): void {
    clearBubbleTimers();
    bubbleEl.classList.remove("is-visible");
    bubbleViewport.classList.remove("is-scrolling");
    delete bubbleEl.dataset.tone;
  }

  function isPetSleeping(): boolean {
    return (
      currentSnapshot?.activity_mode === "休眠" ||
      currentSnapshot?.micro_state?.is_sleeping === true
    );
  }

  function isAutoBubbleSuppressed(): boolean {
    const paused =
      (prefs.auto_pause_fullscreen && powerState.fullscreen_active) ||
      powerState.stealth_active;
    const dnd = prefs.dnd_enabled || powerState.dnd_enabled;
    return isPetSleeping() || dnd || paused || isPomodoroFocusActive(pomoState);
  }

  function renderPomoPill(nowMs: number = Date.now()): void {
    const visible = pomoState.status === "running" || pomoState.status === "paused";
    pomoPill.classList.toggle("is-visible", visible);
    if (!visible) {
      delete pomoPill.dataset.kind;
      delete pomoPill.dataset.status;
      return;
    }
    const rem = getPomodoroRemainingSec(pomoState, nowMs);
    pomoPill.dataset.kind = pomoState.kind;
    pomoPill.dataset.status = pomoState.status;
    pomoClockEl.textContent = formatPomodoroClock(rem);
    pomoTagEl.textContent =
      pomoState.status === "paused" ? "已暂停" : pomoState.label || "专注";
    pomoPill.title =
      pomoState.status === "paused"
        ? "左键继续 · 右键停止番茄钟"
        : "左键暂停 · 右键停止番茄钟";
  }

  function handlePomodoroCompleted(completed: PomodoroState): void {
    if (
      isDisposed() ||
      !completed.sessionId ||
      completed.sessionId === lastCompletedPomoSessionId
    ) {
      return;
    }
    lastCompletedPomoSessionId = completed.sessionId;
    // Play alert sound through audioPlayer (honors mute / sleep / DND / fullscreen gates).
    audioPlayer.play("alert");
    if (!isPetSleeping()) {
      const manifest = renderer.getLoadedManifest?.();
      const stretchOrSuccess =
        completed.kind === "focus"
          ? manifest && "act_stretch" in manifest.clips
            ? "act_stretch"
            : "work_success"
          : "work_success";
      renderer.triggerClip(stretchOrSuccess, { immediate: true, oneShot: true });
      renderer.applyImpulse(0, -68, 0.95);
      showBubble(
        completed.kind === "focus"
          ? "叮~ 专注番茄完成啦！站起来伸个懒腰休息 5 分钟吧~"
          : "休息时间到啦~ 元气满满继续出发喵！",
        "egg",
        5200,
      );
    }
  }

  function applyPomodoroUpdate(next: PomodoroState, fromLocalAction = false): void {
    const prevSession = lastStartedPomoSessionId;
    pomoState = next;
    renderPomoPill();

    if (
      next.status === "running" &&
      next.sessionId &&
      next.sessionId !== prevSession
    ) {
      lastStartedPomoSessionId = next.sessionId;
      if (!isPetSleeping()) {
        if (next.kind === "focus") {
          const manifest = renderer.getLoadedManifest?.();
          const focusClip =
            manifest && "act_code" in manifest.clips && Math.random() < 0.5
              ? "act_code"
              : manifest && "act_note" in manifest.clips
                ? "act_note"
                : "work_think";
          renderer.triggerClip(focusClip, { immediate: true, oneShot: true });
          showBubble(
            `${next.label || "专注"}番茄钟启动啦~ 本喵安静陪你一起专注！`,
            "work",
            3600,
          );
        } else {
          renderer.triggerClip("act_stretch", { immediate: true, oneShot: true });
          showBubble("休息 5 分钟~ 喝口水活动活动肩膀喵！", "success", 3600);
        }
      }
    } else if (next.status === "completed") {
      handlePomodoroCompleted(next);
    } else if (fromLocalAction && next.status === "idle") {
      showBubble("番茄钟已收起，随时再开启专注喵~", undefined, 2600);
    }
  }

  function triggerLocalDialogue(
    category: PetDialogueCategory,
    options: {
      tone?: HakimiBubbleTone;
      durationMs?: number;
      automatic?: boolean;
    } = {},
  ): boolean {
    if (isDisposed()) {
      return false;
    }
    if (options.automatic && isAutoBubbleSuppressed()) {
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
    showBubble(line, options.tone, options.durationMs ?? 3600);
    return true;
  }

  function scheduleBubbleMarqueeAndHide(durationMs: number): void {
    if (isDisposed() || !bubbleEl.classList.contains("is-visible")) {
      return;
    }
    if (durationMs > 0) {
      bubbleTimer = globalThis.setTimeout(() => {
        if (!isDisposed()) {
          hideBubble();
        }
      }, durationMs);
    }

    if (typeof requestAnimationFrame === "function") {
      bubbleScrollRaf = requestAnimationFrame(() => {
        bubbleScrollRaf = null;
        if (isDisposed() || !bubbleEl.classList.contains("is-visible")) {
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
            if (!isDisposed()) {
              hideBubble();
            }
          }, totalMs);
        }
        bubbleScrollTimer = globalThis.setTimeout(() => {
          bubbleScrollTimer = null;
          if (isDisposed() || !bubbleEl.classList.contains("is-visible")) {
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

  function showBubble(
    text: string,
    explicitTone?: HakimiBubbleTone,
    durationMs: number = BUBBLE_DISPLAY_MS,
  ): void {
    if (isDisposed()) {
      return;
    }
    const cleaned = text.trim();
    if (!cleaned) {
      hideBubble();
      return;
    }
    clearBubbleTimers();

    // Exact Hakimi bubble replacement + typewriter reveal + one-way vertical marquee for >2-line text.
    bubbleViewport.classList.remove("is-scrolling");
    if (bubbleText.style) {
      bubbleText.style.transition = "none";
      bubbleText.style.transform = "translate3d(0, 0, 0)";
    }

    const tone = explicitTone !== undefined ? explicitTone : resolveBubbleTone(currentSnapshot);
    if (tone) {
      bubbleEl.dataset.tone = tone;
    } else {
      delete bubbleEl.dataset.tone;
    }
    // Anchor bubble bottom directly above the character's ears (exact reference spacing ~10px above head).
    const headTopY = renderer.getHeadAnchorY?.() ?? 68;
    const bubbleBottomPx = Math.max(
      140,
      Math.min(PET_STAGE_HEIGHT - 46, PET_STAGE_HEIGHT - headTopY + 10),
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
      if (isDisposed()) {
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

  function scheduleNextAmbientBubble(): void {
    if (ambientBubbleTimer !== null) {
      globalThis.clearTimeout(ambientBubbleTimer);
      ambientBubbleTimer = null;
    }
    if (isDisposed()) {
      return;
    }
    const delayMs =
      AMBIENT_BUBBLE_MIN_MS +
      Math.round(Math.random() * (AMBIENT_BUBBLE_MAX_MS - AMBIENT_BUBBLE_MIN_MS));
    ambientBubbleTimer = globalThis.setTimeout(() => {
      ambientBubbleTimer = null;
      if (isDisposed()) {
        return;
      }
      const bubbleBusy = bubbleEl.classList.contains("is-visible");
      if (!bubbleBusy && !draggingWindow && !pointerPressed) {
        triggerLocalDialogue("ambient", { automatic: true, durationMs: 4200 });
      }
      scheduleNextAmbientBubble();
    }, delayMs);
  }

  function showControlTip(btn: HTMLButtonElement): void {
    if (isDisposed()) {
      return;
    }
    const text = btn.dataset.tip?.trim();
    if (!text) {
      hideControlTip();
      return;
    }
    if (tipTimer !== null) {
      globalThis.clearTimeout(tipTimer);
    }
    tipTimer = globalThis.setTimeout(() => {
      if (isDisposed()) {
        return;
      }
      ctrlTipEl.textContent = text;
      const rootRect = root.getBoundingClientRect();
      const btnRect = btn.getBoundingClientRect();
      const centerX = Math.max(
        56,
        Math.min(
          PET_STAGE_WIDTH - 56,
          btnRect.left - rootRect.left + btnRect.width / 2,
        ),
      );
      ctrlTipEl.style.left = `${Math.round(centerX)}px`;
      ctrlTipEl.classList.add("is-visible");
      tipTimer = null;
    }, 20);
  }

  function hideControlTip(): void {
    if (tipTimer !== null) {
      globalThis.clearTimeout(tipTimer);
      tipTimer = null;
    }
    ctrlTipEl.classList.remove("is-visible");
  }

  function syncControlButtonStates(): void {
    dockBtn.classList.toggle("is-active", prefs.docked);
    dockBtn.dataset.tip = prefs.docked ? "取消贴边探头" : "贴边探头";
    muteBtn.classList.toggle("is-active", prefs.muted);
    muteBtn.dataset.tip = prefs.muted ? "已静音（点击恢复）" : "静音";
    const pending = currentSnapshot?.pending_approval_count ?? 0;
    panelBadgeDot.classList.toggle("is-visible", pending > 0);
    panelBtn.dataset.tip =
      pending > 0 ? `控制中心（待审 ${pending} 项）` : "控制中心";
  }

  function setCatHoverState(hovered: boolean): void {
    if (catHovered === hovered) {
      return;
    }
    catHovered = hovered;
    root.classList.toggle("is-cat-hovered", hovered);
    if (hovered && prefs.docked && !draggingWindow) {
      triggerLocalDialogue("dock_peek", { automatic: true, durationMs: 3200 });
    }
    if (!hovered) {
      hideControlTip();
      renderer.setHoverFocus?.(0.5, 0.5, false);
    }
  }

  function isInControlsHoverBridge(x: number, y: number): boolean {
    if (y < 244 || y > PET_STAGE_HEIGHT - 2) {
      return false;
    }
    if (prefs.docked) {
      return prefs.dock_side === "left"
        ? x >= 4 && x <= 156
        : x >= PET_STAGE_WIDTH - 156 && x <= PET_STAGE_WIDTH - 4;
    }
    return x >= 142 && x <= PET_STAGE_WIDTH - 142;
  }

  function updateClickThrough(shouldPassThrough: boolean): void {
    if (isDisposed() || lastClickThrough === shouldPassThrough) {
      return;
    }
    lastClickThrough = shouldPassThrough;
    void ipc.windowSetClickThrough(shouldPassThrough).catch(() => {
      // Safe no-op outside Tauri host.
    });
  }

  function refreshPowerAndTheme(): void {
    if (isDisposed()) {
      return;
    }
    const isSleeping =
      currentSnapshot?.activity_mode === "休眠" ||
      currentSnapshot?.micro_state?.is_sleeping === true;
    const paused =
      (prefs.auto_pause_fullscreen && powerState.fullscreen_active) ||
      powerState.stealth_active;
    const dnd = prefs.dnd_enabled || powerState.dnd_enabled;
    const nightDim = prefs.night_dim_enabled && isNightHour();

    renderer.setPaused(paused);
    renderer.setNightDim(nightDim);
    audioPlayer.setGateState({
      muted: prefs.muted,
      isSleeping,
      fullscreenPaused: paused,
      dndEnabled: dnd,
    });

    root.dataset.docked = prefs.docked ? "true" : "false";
    root.dataset.dockSide = prefs.dock_side;
    root.dataset.nightDim = nightDim ? "true" : "false";
    applyDocumentTheme(prefs.theme_mode, nightDim);
    syncControlButtonStates();
  }

  function updateGlintBadge(snapshot: DesktopStateSnapshot | null): void {
    if (isDisposed()) {
      return;
    }
    if (!snapshot) {
      glintBadge.classList.remove("is-visible");
      return;
    }
    const isSleeping =
      snapshot.activity_mode === "休眠" || snapshot.micro_state.is_sleeping;
    if (isSleeping) {
      glintBadge.classList.remove("is-visible");
      return;
    }

    const pending = snapshot.pending_approval_count;
    const glint = snapshot.background_glint;
    if (pending > 0) {
      if (glintLabel) {
        glintLabel.textContent = `待审 ${pending}`;
      }
      glintBadge.title = "点击打开记忆审批中心";
      glintBadge.classList.add("is-visible");
      return;
    }
    if (glint !== "none") {
      const labels: Record<string, string> = {
        thinking: "思考中",
        tool: "查资料",
        note: "记笔记",
        coding: "敲代码中",
        result: "已完成",
        approval: "有新事项",
      };
      if (glintLabel) {
        glintLabel.textContent = labels[glint] ?? "忙碌中";
      }
      glintBadge.title = "点击打开控制中心";
      glintBadge.classList.add("is-visible");
      return;
    }
    glintBadge.classList.remove("is-visible");
  }

  function isPointerOverOverlay(target: EventTarget | null): boolean {
    if (typeof Node === "undefined" || !(target instanceof Node)) {
      return false;
    }
    return (
      bubbleEl.contains(target) ||
      glintBadge.contains(target) ||
      pomoPill.contains(target) ||
      controlsBar.contains(target)
    );
  }

  const onPointerMove = (ev: PointerEvent): void => {
    if (isDisposed()) {
      return;
    }
    const rect = root.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const y = ev.clientY - rect.top;
    const leftButtonHeld = pointerPressed || (ev.buttons & 1) !== 0;

    // CRITICAL: Receiving `pointermove` proves the Win32 window is currently NOT click-through.
    // If `lastClickThrough` was still cached as `true`, Rust's cursor-recovery cleared WS_EX_TRANSPARENT
    // unilaterally; reset our cache and force an immediate alpha sample so transparent pixels stay click-through.
    const hostJustRecovered = lastClickThrough === true;
    if (hostJustRecovered) {
      lastClickThrough = false;
    }

    if (leftButtonHeld || draggingWindow) {
      // Never toggle click-through while holding left button or dragging.
      setCatHoverState(true);
      updateClickThrough(false);
    } else if (isPointerOverOverlay(ev.target)) {
      hoverBridgeGraceUntil = performance.now() + HOVER_BRIDGE_GRACE_MS;
      setCatHoverState(true);
      updateClickThrough(false);
    } else {
      const now = performance.now();
      let opaqueHit = lastClickThrough === false && !hostJustRecovered;
      if (hostJustRecovered || now - lastHitCheckMs >= HIT_TEST_THROTTLE_MS) {
        lastHitCheckMs = now;
        const alpha = renderer.sampleHitAlpha(x, y);
        opaqueHit = alpha > HIT_ALPHA_THRESHOLD;
      }

      if (opaqueHit) {
        hoverBridgeGraceUntil = now + HOVER_BRIDGE_GRACE_MS;
        updateClickThrough(false);
        setCatHoverState(true);
        const normX = (x - stageBounds.left) / Math.max(1, stageBounds.width);
        const normY = (y - stageBounds.top) / Math.max(1, stageBounds.height);
        renderer.setHoverFocus?.(normX, normY, true);
        const hoverDetected = gestureDetector.onHoverMove(
          { x, y, timeMs: ev.timeStamp },
          stageBounds,
          prefs.docked,
        );
        if (hoverDetected && hoverDetected.kind === "stroke") {
          handleTouchInteraction(hoverDetected.zone, "stroke");
        }
      } else if (
        (catHovered || now <= hoverBridgeGraceUntil) &&
        isInControlsHoverBridge(x, y)
      ) {
        // Keep a narrow transparent bridge between feet and bottom control capsule so moving down never flickers.
        updateClickThrough(false);
        setCatHoverState(true);
      } else {
        updateClickThrough(true);
        setCatHoverState(false);
        gestureDetector.cancel();
      }
    }

    if (draggingWindow) {
      renderer.triggerDrag(true, ev.movementX, ev.movementY);
      return;
    }

    const detected = gestureDetector.onPointerMove(
      { x, y, timeMs: ev.timeStamp },
      stageBounds,
    );
    if (detected && detected.kind === "drag") {
      draggingWindow = true;
      dragStartedAtMs = Date.now();
      renderer.triggerDrag(true, ev.movementX, ev.movementY);
      if (!isPetSleeping()) {
        triggerLocalDialogue("drag", { durationMs: 3000 });
      }
    }
  };

  const onPointerDown = (ev: PointerEvent): void => {
    if (isDisposed() || ev.button !== 0 || isPointerOverOverlay(ev.target)) {
      return;
    }
    const rect = root.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const y = ev.clientY - rect.top;
    if (renderer.sampleHitAlpha(x, y) <= HIT_ALPHA_THRESHOLD) {
      return;
    }
    pointerPressed = true;
    activePointerId = ev.pointerId;
    updateClickThrough(false);
    try {
      root.setPointerCapture?.(ev.pointerId);
    } catch {
      // Safe no-op in headless/jsdom tests.
    }
    gestureDetector.onPointerDown({ x, y, timeMs: ev.timeStamp });
    // Arm Rust 120Hz native Win32 drag immediately so WS_EX_NOACTIVATE dropped DOM pointermoves cannot stall drag.
    void ipc.windowStartDrag().catch(() => {
      // Ignore outside Tauri host.
    });
  };

  const onPointerUp = (ev: PointerEvent): void => {
    if (isDisposed()) {
      return;
    }
    if (activePointerId !== null) {
      try {
        if (root.hasPointerCapture?.(activePointerId)) {
          root.releasePointerCapture?.(activePointerId);
        }
      } catch {
        // Safe no-op outside browser capture.
      }
      activePointerId = null;
    }
    pointerPressed = false;
    const rect = root.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const y = ev.clientY - rect.top;
    if (draggingWindow) {
      const dragDurationMs = Date.now() - dragStartedAtMs;
      draggingWindow = false;
      renderer.triggerDrag(false);
      if (dragDurationMs >= 250 && !isPetSleeping()) {
        triggerLocalDialogue("land", { durationMs: 3000 });
      }
    }
    const detected = gestureDetector.onPointerUp(
      { x, y, timeMs: ev.timeStamp },
      stageBounds,
    );
    if (detected && detected.kind !== "drag") {
      handleTouchInteraction(detected.zone, detected.kind);
    }
  };

  const onPointerLeave = (): void => {
    if (isDisposed()) {
      return;
    }
    if (pointerPressed || draggingWindow) {
      // Native host drag stays active while left button is held even if cursor momentarily leaves bounds.
      return;
    }
    setCatHoverState(false);
    gestureDetector.cancel();
  };

  const onPointerCancel = (): void => {
    if (isDisposed()) {
      return;
    }
    activePointerId = null;
    pointerPressed = false;
    gestureDetector.cancel();
    if (draggingWindow) {
      const dragDurationMs = Date.now() - dragStartedAtMs;
      draggingWindow = false;
      renderer.triggerDrag(false);
      if (dragDurationMs >= 250 && !isPetSleeping()) {
        triggerLocalDialogue("land", { durationMs: 3000 });
      }
    }
  };

  const onContextMenu = (ev: MouseEvent): void => {
    if (isDisposed()) {
      return;
    }
    ev.preventDefault();
    // Right-click directly toggles the Hakimi-style Control Center (no intermediate Quick Card popover).
    void ipc.windowOpenPanel();
  };

  const onBubbleClick = (): void => {
    if (!isDisposed()) {
      hideBubble();
    }
  };

  const onPomoPillClick = (): void => {
    if (isDisposed()) {
      return;
    }
    if (pomoState.status === "running") {
      const paused = pausePomodoroState(pomoState);
      savePomodoroState(paused);
      applyPomodoroUpdate(paused, true);
    } else if (pomoState.status === "paused") {
      const resumed = resumePomodoroState(pomoState);
      savePomodoroState(resumed);
      applyPomodoroUpdate(resumed, true);
    }
  };

  const onPomoPillContextMenu = (ev: MouseEvent): void => {
    ev.preventDefault();
    ev.stopPropagation();
    if (isDisposed()) {
      return;
    }
    const stopped = stopPomodoroState();
    savePomodoroState(stopped);
    applyPomodoroUpdate(stopped, true);
  };

  const onGlintClick = (): void => {
    if (isDisposed()) {
      return;
    }
    const targetTab =
      (currentSnapshot?.pending_approval_count ?? 0) > 0
        ? "memory"
        : "overview";
    void ipc.windowOpenPanel(targetTab);
  };

  const controlButtons = [panelBtn, dockBtn, muteBtn];
  const tipEnterHandlers = new Map<HTMLButtonElement, () => void>();
  for (const btn of controlButtons) {
    tipEnterHandlers.set(btn, () => showControlTip(btn));
  }

  const onPanelBtnClick = (): void => {
    if (isDisposed()) {
      return;
    }
    const targetTab =
      (currentSnapshot?.pending_approval_count ?? 0) > 0
        ? "memory"
        : "interact";
    void ipc.windowOpenPanel(targetTab);
  };

  const onDockBtnClick = (): void => {
    if (isDisposed()) {
      return;
    }
    void ipc.windowToggleEdgeDock(prefs.dock_side);
  };

  const onMuteBtnClick = (): void => {
    if (isDisposed()) {
      return;
    }
    void ipc
      .prefsSave({ muted: !prefs.muted })
      .then((updated) => {
        if (isDisposed()) {
          return;
        }
        prefs = updated;
        refreshPowerAndTheme();
      })
      .catch(() => {
        // Ignore save errors cleanly.
      });
  };

  function handleTouchInteraction(
    zone: "head" | "cheek" | "body",
    gesture: "tap" | "double_tap" | "stroke",
  ): void {
    if (isDisposed()) {
      return;
    }
    if (isPetSleeping()) {
      showBubble("正在呼呼大睡中…晚点再叫我吧");
      renderer.applyImpulse(0, 22, 0.35);
      return;
    }
    renderer.triggerTouch(zone, gesture);
    const touchCategory: PetDialogueCategory =
      gesture === "double_tap"
        ? "double_tap"
        : gesture === "stroke"
          ? "stroke"
          : zone === "head"
            ? "tap_head"
            : zone === "cheek"
              ? "tap_cheek"
              : "tap_body";
    triggerLocalDialogue(touchCategory, {
      tone: gesture === "stroke" || gesture === "double_tap" ? "success" : undefined,
      durationMs: 3400,
    });
    void ipc
      .bridgeSendTouch({
        zone,
        gesture,
        client_ts: Math.floor(Date.now() / 1000),
      })
      .catch(() => {
        // Offline or cooldown errors degrade silently.
      });
  }

  function cleanup(): void {
    if (disposed) {
      return;
    }
    disposed = true;
    signal?.removeEventListener("abort", cleanup);
    if (nightTimer !== null) {
      globalThis.clearInterval(nightTimer);
      nightTimer = null;
    }
    if (ambientBubbleTimer !== null) {
      globalThis.clearTimeout(ambientBubbleTimer);
      ambientBubbleTimer = null;
    }
    if (holidayGreetTimer !== null) {
      globalThis.clearTimeout(holidayGreetTimer);
      holidayGreetTimer = null;
    }
    if (pomoTickTimer !== null) {
      globalThis.clearInterval(pomoTickTimer);
      pomoTickTimer = null;
    }
    clearBubbleTimers();
    if (tipTimer !== null) {
      globalThis.clearTimeout(tipTimer);
      tipTimer = null;
    }
    if (typeof window !== "undefined") {
      const host = window as unknown as NativePetHostHooks;
      delete host.__muaiNativeDragFrame;
      delete host.__muaiNativeDragEnd;
      delete host.__muaiNativeShakeDizzy;
      delete host.__muaiNativeStroll;
    }
    for (const [btn, handler] of tipEnterHandlers) {
      btn.removeEventListener("pointerenter", handler);
      btn.removeEventListener("pointerleave", hideControlTip);
      btn.removeEventListener("focus", handler);
      btn.removeEventListener("blur", hideControlTip);
    }
    bubbleEl.removeEventListener("click", onBubbleClick);
    glintBadge.removeEventListener("click", onGlintClick);
    pomoPill.removeEventListener("click", onPomoPillClick);
    pomoPill.removeEventListener("contextmenu", onPomoPillContextMenu);
    panelBtn.removeEventListener("click", onPanelBtnClick);
    dockBtn.removeEventListener("click", onDockBtnClick);
    muteBtn.removeEventListener("click", onMuteBtnClick);
    root.removeEventListener("pointermove", onPointerMove);
    root.removeEventListener("pointerdown", onPointerDown);
    root.removeEventListener("pointerup", onPointerUp);
    root.removeEventListener("pointerleave", onPointerLeave);
    root.removeEventListener("pointercancel", onPointerCancel);
    root.removeEventListener("lostpointercapture", onPointerCancel);
    root.removeEventListener("contextmenu", onContextMenu);
    unsubSync?.();
    unsubSync = null;
    unsubBubble?.();
    unsubBubble = null;
    unsubCue?.();
    unsubCue = null;
    unsubPomo?.();
    unsubPomo = null;
    unlistenPower?.();
    unlistenPower = null;
    unlistenPrefs?.();
    unlistenPrefs = null;
    renderer.setOnAmbientClip?.(null);
    syncStore.stop();
    renderer.dispose();
  }

  if (isDisposed()) {
    cleanup();
    return { dispose: cleanup };
  }
  signal?.addEventListener("abort", cleanup, { once: true });

  for (const [btn, handler] of tipEnterHandlers) {
    btn.addEventListener("pointerenter", handler);
    btn.addEventListener("pointerleave", hideControlTip);
    btn.addEventListener("focus", handler);
    btn.addEventListener("blur", hideControlTip);
  }
  bubbleEl.addEventListener("click", onBubbleClick);
  glintBadge.addEventListener("click", onGlintClick);
  pomoPill.addEventListener("click", onPomoPillClick);
  pomoPill.addEventListener("contextmenu", onPomoPillContextMenu);
  panelBtn.addEventListener("click", onPanelBtnClick);
  dockBtn.addEventListener("click", onDockBtnClick);
  muteBtn.addEventListener("click", onMuteBtnClick);
  root.addEventListener("pointermove", onPointerMove);
  root.addEventListener("pointerdown", onPointerDown);
  root.addEventListener("pointerup", onPointerUp);
  root.addEventListener("pointerleave", onPointerLeave);
  root.addEventListener("pointercancel", onPointerCancel);
  root.addEventListener("lostpointercapture", onPointerCancel);
  root.addEventListener("contextmenu", onContextMenu);

  if (typeof window !== "undefined") {
    const host = window as unknown as NativePetHostHooks;
    host.__muaiNativeDragFrame = (vx, vy, magnetSide) => {
      if (isDisposed()) {
        return;
      }
      const justStartedDrag = !draggingWindow;
      draggingWindow = true;
      if (justStartedDrag) {
        dragStartedAtMs = Date.now();
        if (!isPetSleeping()) {
          triggerLocalDialogue("drag", { durationMs: 3000 });
        }
      }
      gestureDetector.markExternalDrag();
      if (magnetSide) {
        root.dataset.magnet = magnetSide;
      } else {
        delete root.dataset.magnet;
      }
      renderer.triggerDrag(true, vx, vy);
    };
    host.__muaiNativeDragEnd = (_vx, _vy) => {
      if (isDisposed()) {
        return;
      }
      delete root.dataset.magnet;
      pointerPressed = false;
      activePointerId = null;
      if (draggingWindow) {
        const dragDurationMs = Date.now() - dragStartedAtMs;
        draggingWindow = false;
        gestureDetector.cancel();
        renderer.triggerDrag(false);
        if (dragDurationMs >= 250 && !isPetSleeping()) {
          triggerLocalDialogue("land", { durationMs: 3000 });
        }
      }
    };
    host.__muaiNativeShakeDizzy = () => {
      if (isDisposed()) {
        return;
      }
      renderer.triggerClip("act_spin", { immediate: true, oneShot: true });
      renderer.applyImpulse(0, 60, 1.1);
      showBubble("哇呀呀转晕啦…别甩本喵啦！", "egg", 3400);
    };
    host.__muaiNativeStroll = (active, facingLeft, bouncedSide) => {
      if (isDisposed()) {
        return;
      }
      // During active focus Pomodoro, keep pet calm & quiet instead of strolling around.
      if (active && isPomodoroFocusActive(pomoState)) {
        if (strollingActive) {
          strollingActive = false;
          renderer.setStrollState?.(false, false, null);
        }
        return;
      }
      const wasStrolling = strollingActive;
      strollingActive = active;
      renderer.setStrollState?.(active, facingLeft, bouncedSide);
      if (active && !wasStrolling) {
        triggerLocalDialogue("stroll_start", { automatic: true, durationMs: 3200 });
      } else if (active && bouncedSide) {
        triggerLocalDialogue("stroll_bounce", { automatic: true, durationMs: 3000 });
      }
    };
  }

  await renderer.init({
    stageCanvas,
    contactCanvas,
    hitCanvas,
    fxCanvas,
    width: PET_STAGE_WIDTH,
    height: PET_STAGE_HEIGHT,
    stagePaddingTop: 54,
    stagePaddingBottom: 50,
    stagePaddingX: 8,
    audioPlayer,
  });
  if (isDisposed()) {
    cleanup();
    return { dispose: cleanup };
  }

  try {
    prefs = await ipc.prefsLoad();
  } catch {
    prefs = createDefaultDesktopPrefs();
  }
  if (isDisposed()) {
    cleanup();
    return { dispose: cleanup };
  }

  try {
    powerState = await ipc.powerGetGuardState();
  } catch {
    powerState = createDefaultPowerGuardState();
  }
  if (isDisposed()) {
    cleanup();
    return { dispose: cleanup };
  }

  try {
    const bundle = await ipc.assetReadPackManifest(prefs.pack_id);
    if (isDisposed()) {
      cleanup();
      return { dispose: cleanup };
    }
    await renderer.loadPack(bundle);
  } catch {
    if (isDisposed()) {
      cleanup();
      return { dispose: cleanup };
    }
    await renderer.loadPack({
      pack_id: "fallback_static",
      manifest: createFallbackStaticManifest(),
      asset_base_url: "./assets",
      is_fallback_static: true,
    });
  }
  if (isDisposed()) {
    cleanup();
    return { dispose: cleanup };
  }

  renderer.setEdgeDock(prefs.docked, prefs.dock_side);
  renderer.setOnAmbientClip?.((clipId) => {
    if (isDisposed() || isAutoBubbleSuppressed() || bubbleEl.classList.contains("is-visible")) {
      return;
    }
    const hint = getAmbientClipBubbleHint(clipId);
    if (hint) {
      showBubble(hint, undefined, 3800);
    }
  });
  refreshPowerAndTheme();

  function handleWindowCue(cue: PetWindowCuePayload): void {
    if (isDisposed()) {
      return;
    }
    renderer.noteInteraction?.();
    const manifest = renderer.getLoadedManifest?.();
    const sleeping = isPetSleeping();

    if (cue.kind === "random_play") {
      if (sleeping) {
        showBubble("正在呼呼大睡中…醒来再陪你玩呀");
        return;
      }
      const action = manifest
        ? pickRandomPlayAction(manifest, recentPlayClipIds)
        : null;
      if (action) {
        recentPlayClipIds.push(action.clipId);
        if (recentPlayClipIds.length > 8) {
          recentPlayClipIds.shift();
        }
        renderer.triggerClip(action.clipId, { immediate: true, oneShot: true });
        renderer.applyImpulse(0, -48, 0.75);
        showBubble(action.bubble, "success", 3800);
      } else {
        renderer.triggerClip("click_happy", { immediate: true, oneShot: true });
        showBubble("哒哒~ 陪你玩一会儿星光小游戏！", "success", 3400);
      }
      return;
    }

    if (cue.kind === "chat_keyword") {
      if (sleeping || !manifest) {
        return;
      }
      const match = matchChatKeywordAction(cue.text, manifest);
      if (match) {
        renderer.triggerClip(match.clipId, { immediate: true, oneShot: true });
        renderer.applyImpulse(0, -40, 0.65);
        if (!bubbleEl.classList.contains("is-visible")) {
          showBubble(match.bubble, "egg", 3200);
        }
      }
      return;
    }

    if (cue.kind === "budget_check") {
      if (sleeping) {
        return;
      }
      const decision = resolveBudgetClip(cue.ratio);
      lastBudgetTier = decision.tier;
      if (!manifest || decision.clipId in manifest.clips) {
        renderer.triggerClip(decision.clipId, { immediate: true, oneShot: true });
      }
      showBubble(
        decision.bubble,
        decision.tier === "zero"
          ? "error"
          : decision.tier === "frown"
            ? "permission"
            : "work",
        3800,
      );
      return;
    }

    if (cue.kind === "memory_approved") {
      if (sleeping) {
        return;
      }
      const targetClip =
        manifest && MEMORY_APPROVED_GIFT_ACTION.clipId in manifest.clips
          ? MEMORY_APPROVED_GIFT_ACTION.clipId
          : "click_happy";
      renderer.triggerClip(targetClip, { immediate: true, oneShot: true });
      renderer.applyImpulse(0, -64, 0.9);
      showBubble(MEMORY_APPROVED_GIFT_ACTION.bubble, "egg", 4000);
      return;
    }

    if (cue.kind === "feed_feedback") {
      if (cue.accepted) {
        renderer.triggerFeed(cue.food_name, cue.action_hint);
        triggerLocalDialogue("feed_ok", { tone: "success", durationMs: 3600 });
      } else {
        renderer.applyImpulse(0, 26, 0.45);
        triggerLocalDialogue("feed_stuffed", { tone: "question", durationMs: 3600 });
      }
    }
  }

  unsubCue = subscribePetWindowCue(handleWindowCue);
  renderPomoPill();
  unsubPomo = subscribePomodoroState((next) => {
    if (!isDisposed()) {
      applyPomodoroUpdate(next);
    }
  });
  pomoTickTimer = globalThis.setInterval(() => {
    if (isDisposed() || pomoState.status !== "running") {
      return;
    }
    const nowMs = Date.now();
    const { state: ticked, justCompleted } = tickPomodoroState(pomoState, nowMs);
    pomoState = ticked;
    renderPomoPill(nowMs);
    if (justCompleted) {
      savePomodoroState(ticked);
      handlePomodoroCompleted(ticked);
    }
  }, 1000);

  unsubSync = syncStore.subscribe((syncState) => {
    if (isDisposed()) {
      return;
    }
    currentSnapshot = syncState.snapshot;
    if (syncState.snapshot) {
      renderer.applySnapshot(syncState.snapshot);
      // Detect Token budget tier crossings and trigger 1x one-shot + short bubble.
      const budget = syncState.snapshot.token_budget;
      if (budget && budget.enabled !== false) {
        const limit = Number(budget.daily_limit ?? 0);
        const used = Number(budget.used_tokens ?? 0);
        const ratio =
          typeof budget.utilization_ratio === "number" &&
          Number.isFinite(budget.utilization_ratio)
            ? budget.utilization_ratio
            : limit > 0
              ? used / limit
              : 0;
        const decision = resolveBudgetClip(ratio);
        if (lastBudgetTier !== null && decision.tier !== lastBudgetTier && !isAutoBubbleSuppressed()) {
          const manifest = renderer.getLoadedManifest?.();
          if (!manifest || decision.clipId in manifest.clips) {
            renderer.triggerClip(decision.clipId, { immediate: true, oneShot: true });
          }
          showBubble(
            decision.bubble,
            decision.tier === "zero"
              ? "error"
              : decision.tier === "frown"
                ? "permission"
                : "work",
            3800,
          );
        }
        lastBudgetTier = decision.tier;
      }
    }
    updateGlintBadge(syncState.snapshot);
    refreshPowerAndTheme();
  });

  // One-time holiday startup greeting if today matches an active festival.
  const activeHoliday = getActiveHolidayMatch();
  if (activeHoliday && !holidayGreeted) {
    holidayGreetTimer = globalThis.setTimeout(() => {
      holidayGreetTimer = null;
      if (isDisposed() || holidayGreeted || isAutoBubbleSuppressed()) {
        return;
      }
      holidayGreeted = true;
      const manifest = renderer.getLoadedManifest?.();
      const firstClip = activeHoliday.clips.find(
        (id) => !manifest || id in manifest.clips,
      );
      if (firstClip) {
        renderer.triggerClip(firstClip, { immediate: true, oneShot: true });
      }
      showBubble(activeHoliday.greeting, "egg", 4600);
    }, 4200);
  }

  unsubBubble = syncStore.onBubble((bubble) => {
    if (isDisposed()) {
      return;
    }
    const isSleeping =
      currentSnapshot?.activity_mode === "休眠" ||
      currentSnapshot?.micro_state?.is_sleeping === true;
    if (!isSleeping) {
      showBubble(bubble.text);
    }
  });

  const powerUnsub = await ipc.onPowerState((nextPower) => {
    if (isDisposed()) {
      return;
    }
    powerState = nextPower;
    refreshPowerAndTheme();
  });
  if (isDisposed()) {
    powerUnsub();
    cleanup();
    return { dispose: cleanup };
  }
  unlistenPower = powerUnsub;

  const prefsUnsub = await ipc.onPrefsChanged((nextPrefs) => {
    if (isDisposed()) {
      return;
    }
    const packChanged = nextPrefs.pack_id !== prefs.pack_id;
    const posChanged = nextPrefs.x !== prefs.x || nextPrefs.y !== prefs.y;
    const dockChanged =
      nextPrefs.docked !== prefs.docked ||
      nextPrefs.dock_side !== prefs.dock_side;
    const justDocked = !prefs.docked && nextPrefs.docked;
    prefs = nextPrefs;
    if (posChanged && draggingWindow) {
      // Safeguard if WS_EX_NOACTIVATE dropped pointerup when native drag committed.
      pointerPressed = false;
      activePointerId = null;
      draggingWindow = false;
      gestureDetector.cancel();
      renderer.triggerDrag(false);
    }
    if (dockChanged) {
      renderer.setEdgeDock(prefs.docked, prefs.dock_side);
      if (justDocked && !isPetSleeping()) {
        triggerLocalDialogue("dock_snap", { durationMs: 3200 });
      }
    }
    if (packChanged) {
      void ipc
        .assetReadPackManifest(prefs.pack_id)
        .then((bundle) => {
          if (isDisposed()) {
            return;
          }
          return renderer.loadPack(bundle);
        })
        .catch(() => {
          // Keep current pack if switching fails.
        });
    }
    refreshPowerAndTheme();
  });
  if (isDisposed()) {
    prefsUnsub();
    cleanup();
    return { dispose: cleanup };
  }
  unlistenPrefs = prefsUnsub;

  nightTimer = globalThis.setInterval(() => {
    if (!isDisposed()) {
      refreshPowerAndTheme();
    }
  }, 60_000);
  scheduleNextAmbientBubble();

  await syncStore.start();
  if (isDisposed()) {
    cleanup();
    return { dispose: cleanup };
  }

  return {
    dispose: cleanup,
  };
}
