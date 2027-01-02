import {
  DesktopIpcClient,
  DesktopSyncStore,
  type UnlistenFn,
} from "../../bridge";
import {
  HIT_ALPHA_THRESHOLD,
  PetAudioPlayer,
  SpriteCanvasRenderer,
  getAmbientClipBubbleHint,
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
import type { PetDialogueCategory } from "./pet_dialogues";
import { createPetBubbleController } from "./bubble_view";
import { createPetHudControls } from "./hud_controls";
import { createPetPomoPill } from "./pomo_pill";
import {
  attachNativePetHostHooks,
  createPetCueCoordinator,
} from "./pet_cues";

export const PET_STAGE_WIDTH = 432;
export const PET_STAGE_HEIGHT = 344;
const HIT_TEST_THROTTLE_MS = 28;
const HOVER_BRIDGE_GRACE_MS = 220;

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
  let hoverBridgeGraceUntil = 0;
  let nightTimer: ReturnType<typeof setInterval> | null = null;
  let draggingWindow = false;
  let dragStartedAtMs = 0;
  let strollingActive = false;
  let pointerPressed = false;
  let activePointerId: number | null = null;
  let catHovered = false;
  let disposed = false;

  let unsubSync: UnlistenFn | null = null;
  let unsubBubble: UnlistenFn | null = null;
  let unlistenPower: UnlistenFn | null = null;
  let unlistenPrefs: UnlistenFn | null = null;
  let detachNativeHooks: UnlistenFn | null = null;

  const isDisposed = (): boolean => disposed || Boolean(signal?.aborted);
  const isPetSleeping = (): boolean =>
    currentSnapshot?.activity_mode === "休眠" ||
    currentSnapshot?.micro_state?.is_sleeping === true;

  const root = document.createElement("div");
  root.className = "pet-root";
  root.dataset.docked = "false";
  root.dataset.dockSide = "right";

  const stageWrap = document.createElement("div");
  stageWrap.className = "pet-stage-wrap";
  const makeCanvas = (cls: string): HTMLCanvasElement => {
    const c = document.createElement("canvas");
    c.className = `pet-canvas pet-canvas--${cls}`;
    return c;
  };
  const contactCanvas = makeCanvas("contact");
  const stageCanvas = makeCanvas("stage");
  const fxCanvas = makeCanvas("fx");
  const hitCanvas = makeCanvas("hit");
  stageWrap.append(contactCanvas, stageCanvas, fxCanvas, hitCanvas);

  let pomoCtrlRef: { isFocusActive(): boolean } | null = null;
  const isAutoBubbleSuppressed = (): boolean => {
    const paused =
      (prefs.auto_pause_fullscreen && powerState.fullscreen_active) ||
      powerState.stealth_active;
    const dnd = prefs.dnd_enabled || powerState.dnd_enabled;
    return isPetSleeping() || dnd || paused || Boolean(pomoCtrlRef?.isFocusActive());
  };

  const bubbleCtrl = createPetBubbleController({
    stageHeight: PET_STAGE_HEIGHT,
    isDisposed,
    getSnapshot: () => currentSnapshot,
    getHeadAnchorY: () => renderer.getHeadAnchorY?.() ?? 68,
    isAutoBubbleSuppressed,
    isInteractionBusy: () => draggingWindow || pointerPressed,
  });

  const pomoCtrl = createPetPomoPill({
    renderer,
    audioPlayer,
    isDisposed,
    isPetSleeping,
    showBubble: (text, tone, durationMs) => bubbleCtrl.show(text, tone, durationMs),
  });
  pomoCtrlRef = pomoCtrl;

  const cueCoordinator = createPetCueCoordinator({
    renderer,
    bubbleCtrl,
    isDisposed,
    isPetSleeping,
    isAutoBubbleSuppressed,
  });

  const hudCtrl = createPetHudControls({
    root,
    stageWidth: PET_STAGE_WIDTH,
    stageHeight: PET_STAGE_HEIGHT,
    isDisposed,
    onGlintClick: () => {
      if (isDisposed()) return;
      const targetTab =
        (currentSnapshot?.pending_approval_count ?? 0) > 0 ? "memory" : "overview";
      void ipc.windowOpenPanel(targetTab);
    },
    onPanelClick: () => {
      if (isDisposed()) return;
      const targetTab =
        (currentSnapshot?.pending_approval_count ?? 0) > 0 ? "memory" : "interact";
      void ipc.windowOpenPanel(targetTab);
    },
    onDockClick: () => {
      if (!isDisposed()) {
        void ipc.windowToggleEdgeDock(prefs.dock_side);
      }
    },
    onMuteClick: () => {
      if (isDisposed()) return;
      void ipc
        .prefsSave({ muted: !prefs.muted })
        .then((updated) => {
          if (isDisposed()) return;
          prefs = updated;
          refreshPowerAndTheme();
        })
        .catch(() => {});
    },
  });

  root.append(
    stageWrap,
    bubbleCtrl.element,
    hudCtrl.glintBadge,
    pomoCtrl.element,
    hudCtrl.ctrlTipEl,
    hudCtrl.controlsBar,
  );
  container.replaceChildren(root);

  const stageBounds: StageBounds = {
    left: 16,
    top: 54,
    width: PET_STAGE_WIDTH - 32,
    height: PET_STAGE_HEIGHT - 104,
  };

  function setCatHoverState(hovered: boolean): void {
    if (catHovered === hovered) return;
    catHovered = hovered;
    root.classList.toggle("is-cat-hovered", hovered);
    if (hovered && prefs.docked && !draggingWindow) {
      bubbleCtrl.triggerLocalDialogue("dock_peek", { automatic: true, durationMs: 3200 });
    }
    if (!hovered) {
      hudCtrl.hideControlTip();
      renderer.setHoverFocus?.(0.5, 0.5, false);
    }
  }

  function updateClickThrough(shouldPassThrough: boolean): void {
    if (isDisposed() || lastClickThrough === shouldPassThrough) return;
    lastClickThrough = shouldPassThrough;
    void ipc.windowSetClickThrough(shouldPassThrough).catch(() => {});
  }

  function refreshPowerAndTheme(): void {
    if (isDisposed()) return;
    const paused =
      (prefs.auto_pause_fullscreen && powerState.fullscreen_active) ||
      powerState.stealth_active;
    const dnd = prefs.dnd_enabled || powerState.dnd_enabled;
    const nightDim = prefs.night_dim_enabled && isNightHour();

    renderer.setPaused(paused);
    renderer.setNightDim(nightDim);
    audioPlayer.setGateState({
      muted: prefs.muted,
      isSleeping: isPetSleeping(),
      fullscreenPaused: paused,
      dndEnabled: dnd,
    });

    root.dataset.docked = prefs.docked ? "true" : "false";
    root.dataset.dockSide = prefs.dock_side;
    root.dataset.nightDim = nightDim ? "true" : "false";
    applyDocumentTheme(prefs.theme_mode, nightDim);
    hudCtrl.syncControlButtonStates(prefs, currentSnapshot);
  }

  function isPointerOverOverlay(target: EventTarget | null): boolean {
    if (typeof Node === "undefined" || !(target instanceof Node)) return false;
    return (
      bubbleCtrl.containsTarget(target) ||
      hudCtrl.containsTarget(target) ||
      pomoCtrl.containsTarget(target)
    );
  }

  function handleTouchInteraction(
    zone: "head" | "cheek" | "body",
    gesture: "tap" | "double_tap" | "stroke",
  ): void {
    if (isDisposed()) return;
    if (isPetSleeping()) {
      bubbleCtrl.show("正在呼呼大睡中…晚点再叫我吧");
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
    bubbleCtrl.triggerLocalDialogue(touchCategory, {
      tone: gesture === "stroke" || gesture === "double_tap" ? "success" : undefined,
      durationMs: 3400,
    });
    void ipc
      .bridgeSendTouch({ zone, gesture, client_ts: Math.floor(Date.now() / 1000) })
      .catch(() => {});
  }

  function finishDraggingState(): void {
    if (!draggingWindow) return;
    const dragDurationMs = Date.now() - dragStartedAtMs;
    draggingWindow = false;
    renderer.triggerDrag(false);
    if (dragDurationMs >= 250 && !isPetSleeping()) {
      bubbleCtrl.triggerLocalDialogue("land", { durationMs: 3000 });
    }
  }

  const onPointerMove = (ev: PointerEvent): void => {
    if (isDisposed()) return;
    const rect = root.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const y = ev.clientY - rect.top;
    const leftButtonHeld = pointerPressed || (ev.buttons & 1) !== 0;

    const hostJustRecovered = lastClickThrough === true;
    if (hostJustRecovered) lastClickThrough = false;

    if (leftButtonHeld || draggingWindow) {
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
        opaqueHit = renderer.sampleHitAlpha(x, y) > HIT_ALPHA_THRESHOLD;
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
        hudCtrl.isInControlsHoverBridge(x, y, prefs)
      ) {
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
        bubbleCtrl.triggerLocalDialogue("drag", { durationMs: 3000 });
      }
    }
  };

  const onPointerDown = (ev: PointerEvent): void => {
    if (isDisposed() || ev.button !== 0 || isPointerOverOverlay(ev.target)) return;
    const rect = root.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const y = ev.clientY - rect.top;
    if (renderer.sampleHitAlpha(x, y) <= HIT_ALPHA_THRESHOLD) return;
    pointerPressed = true;
    activePointerId = ev.pointerId;
    updateClickThrough(false);
    try {
      root.setPointerCapture?.(ev.pointerId);
    } catch {
      // Safe no-op in headless/jsdom tests.
    }
    gestureDetector.onPointerDown({ x, y, timeMs: ev.timeStamp });
    void ipc.windowStartDrag().catch(() => {});
  };

  const onPointerUp = (ev: PointerEvent): void => {
    if (isDisposed()) return;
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
    finishDraggingState();
    const detected = gestureDetector.onPointerUp(
      { x, y, timeMs: ev.timeStamp },
      stageBounds,
    );
    if (detected && detected.kind !== "drag") {
      handleTouchInteraction(detected.zone, detected.kind);
    }
  };

  const onPointerLeave = (): void => {
    if (isDisposed() || pointerPressed || draggingWindow) return;
    setCatHoverState(false);
    gestureDetector.cancel();
  };

  const onPointerCancel = (): void => {
    if (isDisposed()) return;
    activePointerId = null;
    pointerPressed = false;
    gestureDetector.cancel();
    finishDraggingState();
  };

  const onContextMenu = (ev: MouseEvent): void => {
    if (isDisposed()) return;
    ev.preventDefault();
    void ipc.windowOpenPanel();
  };

  function cleanup(): void {
    if (disposed) return;
    disposed = true;
    signal?.removeEventListener("abort", cleanup);
    if (nightTimer !== null) {
      globalThis.clearInterval(nightTimer);
      nightTimer = null;
    }
    detachNativeHooks?.();
    detachNativeHooks = null;
    cueCoordinator.dispose();
    bubbleCtrl.dispose();
    hudCtrl.dispose();
    pomoCtrl.dispose();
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
    renderer.setOnAmbientClip?.(null);
    syncStore.stop();
    renderer.dispose();
  }

  const abortIfDisposed = (): PetWindowHandle | null => {
    if (!isDisposed()) return null;
    cleanup();
    return { dispose: cleanup };
  };

  if (abortIfDisposed()) return { dispose: cleanup };
  signal?.addEventListener("abort", cleanup, { once: true });

  root.addEventListener("pointermove", onPointerMove);
  root.addEventListener("pointerdown", onPointerDown);
  root.addEventListener("pointerup", onPointerUp);
  root.addEventListener("pointerleave", onPointerLeave);
  root.addEventListener("pointercancel", onPointerCancel);
  root.addEventListener("lostpointercapture", onPointerCancel);
  root.addEventListener("contextmenu", onContextMenu);

  detachNativeHooks = attachNativePetHostHooks({
    onDragFrame: (vx, vy, magnetSide) => {
      if (isDisposed()) return;
      const justStartedDrag = !draggingWindow;
      draggingWindow = true;
      if (justStartedDrag) {
        dragStartedAtMs = Date.now();
        if (!isPetSleeping()) {
          bubbleCtrl.triggerLocalDialogue("drag", { durationMs: 3000 });
        }
      }
      gestureDetector.markExternalDrag();
      if (magnetSide) {
        root.dataset.magnet = magnetSide;
      } else {
        delete root.dataset.magnet;
      }
      renderer.triggerDrag(true, vx, vy);
    },
    onDragEnd: (_vx, _vy) => {
      if (isDisposed()) return;
      delete root.dataset.magnet;
      pointerPressed = false;
      activePointerId = null;
      if (draggingWindow) {
        gestureDetector.cancel();
        finishDraggingState();
      }
    },
    onShakeDizzy: () => {
      if (isDisposed()) return;
      renderer.triggerClip("act_spin", { immediate: true, oneShot: true });
      renderer.applyImpulse(0, 60, 1.1);
      bubbleCtrl.show("哇呀呀转晕啦…别甩本喵啦！", "egg", 3400);
    },
    onStroll: (active, facingLeft, bouncedSide) => {
      if (isDisposed()) return;
      if (active && pomoCtrl.isFocusActive()) {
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
        bubbleCtrl.triggerLocalDialogue("stroll_start", { automatic: true, durationMs: 3200 });
      } else if (active && bouncedSide) {
        bubbleCtrl.triggerLocalDialogue("stroll_bounce", { automatic: true, durationMs: 3000 });
      }
    },
  });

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
  if (abortIfDisposed()) return { dispose: cleanup };

  try {
    prefs = await ipc.prefsLoad();
  } catch {
    prefs = createDefaultDesktopPrefs();
  }
  if (abortIfDisposed()) return { dispose: cleanup };

  try {
    powerState = await ipc.powerGetGuardState();
  } catch {
    powerState = createDefaultPowerGuardState();
  }
  if (abortIfDisposed()) return { dispose: cleanup };

  try {
    const bundle = await ipc.assetReadPackManifest(prefs.pack_id);
    if (abortIfDisposed()) return { dispose: cleanup };
    await renderer.loadPack(bundle);
  } catch {
    if (abortIfDisposed()) return { dispose: cleanup };
    await renderer.loadPack({
      pack_id: "fallback_static",
      manifest: createFallbackStaticManifest(),
      asset_base_url: "./assets",
      is_fallback_static: true,
    });
  }
  if (abortIfDisposed()) return { dispose: cleanup };

  renderer.setEdgeDock(prefs.docked, prefs.dock_side);
  renderer.setOnAmbientClip?.((clipId) => {
    if (isDisposed() || isAutoBubbleSuppressed() || bubbleCtrl.isVisible()) return;
    const hint = getAmbientClipBubbleHint(clipId);
    if (hint) bubbleCtrl.show(hint, undefined, 3800);
  });
  refreshPowerAndTheme();

  cueCoordinator.start();
  pomoCtrl.start();

  unsubSync = syncStore.subscribe((syncState) => {
    if (isDisposed()) return;
    currentSnapshot = syncState.snapshot;
    if (syncState.snapshot) {
      renderer.applySnapshot(syncState.snapshot);
      cueCoordinator.onSnapshotBudget(syncState.snapshot);
    }
    hudCtrl.updateGlintBadge(syncState.snapshot);
    refreshPowerAndTheme();
  });

  unsubBubble = syncStore.onBubble((bubble) => {
    if (!isDisposed() && !isPetSleeping()) {
      bubbleCtrl.show(bubble.text);
    }
  });

  const powerUnsub = await ipc.onPowerState((nextPower) => {
    if (isDisposed()) return;
    powerState = nextPower;
    refreshPowerAndTheme();
  });
  if (isDisposed()) {
    powerUnsub();
    return abortIfDisposed() ?? { dispose: cleanup };
  }
  unlistenPower = powerUnsub;

  const prefsUnsub = await ipc.onPrefsChanged((nextPrefs) => {
    if (isDisposed()) return;
    const packChanged = nextPrefs.pack_id !== prefs.pack_id;
    const posChanged = nextPrefs.x !== prefs.x || nextPrefs.y !== prefs.y;
    const dockChanged =
      nextPrefs.docked !== prefs.docked ||
      nextPrefs.dock_side !== prefs.dock_side;
    const justDocked = !prefs.docked && nextPrefs.docked;
    prefs = nextPrefs;
    if (posChanged && draggingWindow) {
      pointerPressed = false;
      activePointerId = null;
      draggingWindow = false;
      gestureDetector.cancel();
      renderer.triggerDrag(false);
    }
    if (dockChanged) {
      renderer.setEdgeDock(prefs.docked, prefs.dock_side);
      if (justDocked && !isPetSleeping()) {
        bubbleCtrl.triggerLocalDialogue("dock_snap", { durationMs: 3200 });
      }
    }
    if (packChanged) {
      void ipc
        .assetReadPackManifest(prefs.pack_id)
        .then((bundle) => (isDisposed() ? undefined : renderer.loadPack(bundle)))
        .catch(() => {});
    }
    refreshPowerAndTheme();
  });
  if (isDisposed()) {
    prefsUnsub();
    return abortIfDisposed() ?? { dispose: cleanup };
  }
  unlistenPrefs = prefsUnsub;

  nightTimer = globalThis.setInterval(() => {
    if (!isDisposed()) refreshPowerAndTheme();
  }, 60_000);
  bubbleCtrl.startAmbientSchedule();

  await syncStore.start();
  return abortIfDisposed() ?? { dispose: cleanup };
}
