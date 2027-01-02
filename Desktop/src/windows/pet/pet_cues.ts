import {
  subscribePetWindowCue,
  type PetWindowCuePayload,
  type UnlistenFn,
} from "../../bridge";
import {
  MEMORY_APPROVED_GIFT_ACTION,
  getActiveHolidayMatch,
  matchChatKeywordAction,
  pickRandomPlayAction,
  resolveBudgetClip,
  type BudgetTierId,
  type PetRenderer,
} from "../../renderer";
import type { DesktopStateSnapshot } from "../../types";
import type { PetBubbleController } from "./bubble_view";

export interface PetCueCoordinatorOptions {
  renderer: PetRenderer;
  bubbleCtrl: PetBubbleController;
  isDisposed(): boolean;
  isPetSleeping(): boolean;
  isAutoBubbleSuppressed(): boolean;
}

export interface PetCueCoordinator {
  start(): void;
  onSnapshotBudget(snapshot: DesktopStateSnapshot): void;
  dispose(): void;
}

function budgetToneForTier(tier: BudgetTierId): "error" | "permission" | "work" {
  return tier === "zero" ? "error" : tier === "frown" ? "permission" : "work";
}

export function createPetCueCoordinator(
  opts: PetCueCoordinatorOptions,
): PetCueCoordinator {
  let lastBudgetTier: BudgetTierId | null = null;
  let holidayGreeted = false;
  let holidayGreetTimer: ReturnType<typeof setTimeout> | null = null;
  let unsubCue: UnlistenFn | null = null;
  const recentPlayClipIds: string[] = [];

  function handleWindowCue(cue: PetWindowCuePayload): void {
    if (opts.isDisposed()) return;
    opts.renderer.noteInteraction?.();
    const manifest = opts.renderer.getLoadedManifest?.();
    const sleeping = opts.isPetSleeping();

    if (cue.kind === "random_play") {
      if (sleeping) {
        opts.bubbleCtrl.show("正在呼呼大睡中…醒来再陪你玩呀");
        return;
      }
      const action = manifest
        ? pickRandomPlayAction(manifest, recentPlayClipIds)
        : null;
      if (action) {
        recentPlayClipIds.push(action.clipId);
        if (recentPlayClipIds.length > 8) recentPlayClipIds.shift();
        opts.renderer.triggerClip(action.clipId, { immediate: true, oneShot: true });
        opts.renderer.applyImpulse(0, -48, 0.75);
        opts.bubbleCtrl.show(action.bubble, "success", 3800);
      } else {
        opts.renderer.triggerClip("click_happy", { immediate: true, oneShot: true });
        opts.bubbleCtrl.show("哒哒~ 陪你玩一会儿星光小游戏！", "success", 3400);
      }
      return;
    }

    if (cue.kind === "chat_keyword") {
      if (sleeping || !manifest) return;
      const match = matchChatKeywordAction(cue.text, manifest);
      if (match) {
        opts.renderer.triggerClip(match.clipId, { immediate: true, oneShot: true });
        opts.renderer.applyImpulse(0, -40, 0.65);
        if (!opts.bubbleCtrl.isVisible()) {
          opts.bubbleCtrl.show(match.bubble, "egg", 3200);
        }
      }
      return;
    }

    if (cue.kind === "budget_check") {
      if (sleeping) return;
      const decision = resolveBudgetClip(cue.ratio);
      lastBudgetTier = decision.tier;
      if (!manifest || decision.clipId in manifest.clips) {
        opts.renderer.triggerClip(decision.clipId, { immediate: true, oneShot: true });
      }
      opts.bubbleCtrl.show(decision.bubble, budgetToneForTier(decision.tier), 3800);
      return;
    }

    if (cue.kind === "memory_approved") {
      if (sleeping) return;
      const targetClip =
        manifest && MEMORY_APPROVED_GIFT_ACTION.clipId in manifest.clips
          ? MEMORY_APPROVED_GIFT_ACTION.clipId
          : "click_happy";
      opts.renderer.triggerClip(targetClip, { immediate: true, oneShot: true });
      opts.renderer.applyImpulse(0, -64, 0.9);
      opts.bubbleCtrl.show(MEMORY_APPROVED_GIFT_ACTION.bubble, "egg", 4000);
      return;
    }

    if (cue.kind === "feed_feedback") {
      if (cue.accepted) {
        opts.renderer.triggerFeed(cue.food_name, cue.action_hint);
        opts.bubbleCtrl.triggerLocalDialogue("feed_ok", {
          tone: "success",
          durationMs: 3600,
        });
      } else {
        opts.renderer.applyImpulse(0, 26, 0.45);
        opts.bubbleCtrl.triggerLocalDialogue("feed_stuffed", {
          tone: "question",
          durationMs: 3600,
        });
      }
    }
  }

  return {
    start() {
      unsubCue = subscribePetWindowCue(handleWindowCue);
      const activeHoliday = getActiveHolidayMatch();
      if (activeHoliday && !holidayGreeted) {
        holidayGreetTimer = globalThis.setTimeout(() => {
          holidayGreetTimer = null;
          if (opts.isDisposed() || holidayGreeted || opts.isAutoBubbleSuppressed()) {
            return;
          }
          holidayGreeted = true;
          const manifest = opts.renderer.getLoadedManifest?.();
          const firstClip = activeHoliday.clips.find(
            (id) => !manifest || id in manifest.clips,
          );
          if (firstClip) {
            opts.renderer.triggerClip(firstClip, { immediate: true, oneShot: true });
          }
          opts.bubbleCtrl.show(activeHoliday.greeting, "egg", 4600);
        }, 4200);
      }
    },
    onSnapshotBudget(snapshot: DesktopStateSnapshot) {
      const budget = snapshot.token_budget;
      if (!budget || budget.enabled === false) {
        return;
      }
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
      if (
        lastBudgetTier !== null &&
        decision.tier !== lastBudgetTier &&
        !opts.isAutoBubbleSuppressed()
      ) {
        const manifest = opts.renderer.getLoadedManifest?.();
        if (!manifest || decision.clipId in manifest.clips) {
          opts.renderer.triggerClip(decision.clipId, { immediate: true, oneShot: true });
        }
        opts.bubbleCtrl.show(decision.bubble, budgetToneForTier(decision.tier), 3800);
      }
      lastBudgetTier = decision.tier;
    },
    dispose() {
      if (holidayGreetTimer !== null) {
        globalThis.clearTimeout(holidayGreetTimer);
        holidayGreetTimer = null;
      }
      unsubCue?.();
      unsubCue = null;
    },
  };
}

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

export interface NativeHostBridgeHandlers {
  onDragFrame(vx: number, vy: number, magnetSide: "left" | "right" | null): void;
  onDragEnd(vx: number, vy: number): void;
  onShakeDizzy(): void;
  onStroll(
    active: boolean,
    facingLeft: boolean,
    bouncedSide: "left" | "right" | "top" | "bottom" | null,
  ): void;
}

export function attachNativePetHostHooks(
  handlers: NativeHostBridgeHandlers,
): () => void {
  if (typeof window === "undefined") {
    return () => {};
  }
  const host = window as unknown as NativePetHostHooks;
  host.__muaiNativeDragFrame = handlers.onDragFrame;
  host.__muaiNativeDragEnd = handlers.onDragEnd;
  host.__muaiNativeShakeDizzy = handlers.onShakeDizzy;
  host.__muaiNativeStroll = handlers.onStroll;
  return () => {
    delete host.__muaiNativeDragFrame;
    delete host.__muaiNativeDragEnd;
    delete host.__muaiNativeShakeDizzy;
    delete host.__muaiNativeStroll;
  };
}
