import {
  DesktopIpcClient,
  DesktopSyncStore,
  type UnlistenFn,
} from "../../bridge";
import {
  HIT_ALPHA_THRESHOLD,
  PetAudioPlayer,
  SpriteCanvasRenderer,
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

export const PET_STAGE_WIDTH = 340;
export const PET_STAGE_HEIGHT = 380;
const HIT_TEST_THROTTLE_MS = 32;
const BUBBLE_DISPLAY_MS = 6000;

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

  let prefs: DesktopPrefs = createDefaultDesktopPrefs();
  let powerState: PowerGuardState = createDefaultPowerGuardState();
  let currentSnapshot: DesktopStateSnapshot | null = null;
  let lastClickThrough: boolean | null = null;
  let lastHitCheckMs = 0;
  let bubbleTimer: ReturnType<typeof setTimeout> | null = null;
  let nightTimer: ReturnType<typeof setInterval> | null = null;
  let draggingWindow = false;
  let pointerPressed = false;
  let activePointerId: number | null = null;
  let disposed = false;

  let unsubSync: UnlistenFn | null = null;
  let unsubBubble: UnlistenFn | null = null;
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
  bubbleEl.title = "点击收起";

  const glintBadge = document.createElement("button");
  glintBadge.type = "button";
  glintBadge.className = "pet-glint-badge";
  glintBadge.innerHTML = `<span class="pet-glint-dot"></span><span class="pet-glint-label"></span>`;
  const glintLabel = glintBadge.querySelector(
    ".pet-glint-label",
  ) as HTMLSpanElement | null;

  const quickTrigger = document.createElement("button");
  quickTrigger.type = "button";
  quickTrigger.className = "pet-quick-trigger";
  quickTrigger.title = "打开轻交互卡片";
  quickTrigger.textContent = "✦";

  const stageWrap = document.createElement("div");
  stageWrap.className = "pet-stage-wrap";

  const contactCanvas = document.createElement("canvas");
  contactCanvas.className = "pet-canvas pet-canvas--contact";

  const stageCanvas = document.createElement("canvas");
  stageCanvas.className = "pet-canvas pet-canvas--stage";

  const hitCanvas = document.createElement("canvas");
  hitCanvas.className = "pet-canvas pet-canvas--hit";

  stageWrap.append(contactCanvas, stageCanvas, hitCanvas);
  root.append(stageWrap, bubbleEl, glintBadge, quickTrigger);
  container.replaceChildren(root);

  const stageBounds: StageBounds = {
    left: 24,
    top: 76,
    width: PET_STAGE_WIDTH - 48,
    height: PET_STAGE_HEIGHT - 110,
  };

  function showBubble(text: string): void {
    if (isDisposed()) {
      return;
    }
    const cleaned = text.trim();
    if (!cleaned) {
      return;
    }
    bubbleEl.textContent = cleaned;
    bubbleEl.classList.add("is-visible");
    if (bubbleTimer !== null) {
      globalThis.clearTimeout(bubbleTimer);
    }
    bubbleTimer = globalThis.setTimeout(() => {
      if (!isDisposed()) {
        bubbleEl.classList.remove("is-visible");
      }
      bubbleTimer = null;
    }, BUBBLE_DISPLAY_MS);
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
      quickTrigger.contains(target)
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

    if (leftButtonHeld || draggingWindow) {
      // Never toggle click-through while holding left button or dragging.
      updateClickThrough(false);
    } else if (isPointerOverOverlay(ev.target)) {
      updateClickThrough(false);
    } else {
      const now = performance.now();
      let opaqueHit = lastClickThrough === false;
      if (now - lastHitCheckMs >= HIT_TEST_THROTTLE_MS) {
        lastHitCheckMs = now;
        const alpha = renderer.sampleHitAlpha(x, y);
        opaqueHit = alpha > HIT_ALPHA_THRESHOLD;
        updateClickThrough(!opaqueHit);
      }
      if (opaqueHit) {
        const hoverDetected = gestureDetector.onHoverMove(
          { x, y, timeMs: ev.timeStamp },
          stageBounds,
        );
        if (hoverDetected && hoverDetected.kind === "stroke") {
          handleTouchInteraction(hoverDetected.zone, "stroke");
        }
      } else {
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
      renderer.triggerDrag(true, ev.movementX, ev.movementY);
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
      draggingWindow = false;
      renderer.triggerDrag(false);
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
      draggingWindow = false;
      renderer.triggerDrag(false);
    }
  };

  const onContextMenu = (ev: MouseEvent): void => {
    if (isDisposed()) {
      return;
    }
    ev.preventDefault();
    void ipc.windowOpenPopover({
      tab: "chat",
      anchor_x: Math.round(ev.screenX),
      anchor_y: Math.round(ev.screenY),
    });
  };

  const onBubbleClick = (): void => {
    if (!isDisposed()) {
      bubbleEl.classList.remove("is-visible");
    }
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

  const onQuickTriggerClick = (): void => {
    if (isDisposed()) {
      return;
    }
    void ipc.windowOpenPopover({ tab: "chat" });
  };

  function handleTouchInteraction(
    zone: "head" | "cheek" | "body",
    gesture: "tap" | "double_tap" | "stroke",
  ): void {
    if (isDisposed()) {
      return;
    }
    const isSleeping =
      currentSnapshot?.activity_mode === "休眠" ||
      currentSnapshot?.micro_state?.is_sleeping === true;
    if (isSleeping) {
      showBubble("正在呼呼大睡中…晚点再叫我吧");
      renderer.applyImpulse(0, 22, 0.35);
      return;
    }
    renderer.triggerTouch(zone, gesture);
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
    if (bubbleTimer !== null) {
      globalThis.clearTimeout(bubbleTimer);
      bubbleTimer = null;
    }
    bubbleEl.removeEventListener("click", onBubbleClick);
    glintBadge.removeEventListener("click", onGlintClick);
    quickTrigger.removeEventListener("click", onQuickTriggerClick);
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
    unlistenPower?.();
    unlistenPower = null;
    unlistenPrefs?.();
    unlistenPrefs = null;
    syncStore.stop();
    renderer.dispose();
  }

  if (isDisposed()) {
    cleanup();
    return { dispose: cleanup };
  }
  signal?.addEventListener("abort", cleanup, { once: true });

  bubbleEl.addEventListener("click", onBubbleClick);
  glintBadge.addEventListener("click", onGlintClick);
  quickTrigger.addEventListener("click", onQuickTriggerClick);
  root.addEventListener("pointermove", onPointerMove);
  root.addEventListener("pointerdown", onPointerDown);
  root.addEventListener("pointerup", onPointerUp);
  root.addEventListener("pointerleave", onPointerLeave);
  root.addEventListener("pointercancel", onPointerCancel);
  root.addEventListener("lostpointercapture", onPointerCancel);
  root.addEventListener("contextmenu", onContextMenu);

  await renderer.init({
    stageCanvas,
    contactCanvas,
    hitCanvas,
    width: PET_STAGE_WIDTH,
    height: PET_STAGE_HEIGHT,
    stagePaddingTop: 76,
    stagePaddingBottom: 34,
    stagePaddingX: 24,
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
  refreshPowerAndTheme();

  unsubSync = syncStore.subscribe((syncState) => {
    if (isDisposed()) {
      return;
    }
    currentSnapshot = syncState.snapshot;
    if (syncState.snapshot) {
      renderer.applySnapshot(syncState.snapshot);
    }
    updateGlintBadge(syncState.snapshot);
    refreshPowerAndTheme();
  });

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

  await syncStore.start();
  if (isDisposed()) {
    cleanup();
    return { dispose: cleanup };
  }

  return {
    dispose: cleanup,
  };
}
