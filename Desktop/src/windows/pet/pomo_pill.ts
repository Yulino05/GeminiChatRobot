import {
  formatPomodoroClock,
  getPomodoroRemainingSec,
  isPomodoroFocusActive,
  loadPomodoroState,
  pausePomodoroState,
  resumePomodoroState,
  savePomodoroState,
  stopPomodoroState,
  subscribePomodoroState,
  tickPomodoroState,
  type PomodoroState,
  type UnlistenFn,
} from "../../bridge";
import type { PetAudioPlayer, PetRenderer } from "../../renderer";
import type { HakimiBubbleTone } from "./bubble_view";

export interface PetPomoPillOptions {
  renderer: PetRenderer;
  audioPlayer: PetAudioPlayer;
  isDisposed(): boolean;
  isPetSleeping(): boolean;
  showBubble(text: string, tone?: HakimiBubbleTone, durationMs?: number): void;
}

export interface PetPomoPillController {
  readonly element: HTMLButtonElement;
  isFocusActive(): boolean;
  containsTarget(target: Node): boolean;
  start(): void;
  dispose(): void;
}

export function createPetPomoPill(
  opts: PetPomoPillOptions,
): PetPomoPillController {
  let pomoState: PomodoroState = loadPomodoroState();
  let lastStartedPomoSessionId = pomoState.sessionId;
  let lastCompletedPomoSessionId =
    pomoState.status === "completed" ? pomoState.sessionId : "";
  let pomoTickTimer: ReturnType<typeof setInterval> | null = null;
  let unsubPomo: UnlistenFn | null = null;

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
      opts.isDisposed() ||
      !completed.sessionId ||
      completed.sessionId === lastCompletedPomoSessionId
    ) {
      return;
    }
    lastCompletedPomoSessionId = completed.sessionId;
    opts.audioPlayer.play("alert");
    if (!opts.isPetSleeping()) {
      const manifest = opts.renderer.getLoadedManifest?.();
      const stretchOrSuccess =
        completed.kind === "focus"
          ? manifest && "act_stretch" in manifest.clips
            ? "act_stretch"
            : "work_success"
          : "work_success";
      opts.renderer.triggerClip(stretchOrSuccess, { immediate: true, oneShot: true });
      opts.renderer.applyImpulse(0, -68, 0.95);
      opts.showBubble(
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
      if (!opts.isPetSleeping()) {
        if (next.kind === "focus") {
          const manifest = opts.renderer.getLoadedManifest?.();
          const focusClip =
            manifest && "act_code" in manifest.clips && Math.random() < 0.5
              ? "act_code"
              : manifest && "act_note" in manifest.clips
                ? "act_note"
                : "work_think";
          opts.renderer.triggerClip(focusClip, { immediate: true, oneShot: true });
          opts.showBubble(
            `${next.label || "专注"}番茄钟启动啦~ 本喵安静陪你一起专注！`,
            "work",
            3600,
          );
        } else {
          opts.renderer.triggerClip("act_stretch", { immediate: true, oneShot: true });
          opts.showBubble("休息 5 分钟~ 喝口水活动活动肩膀喵！", "success", 3600);
        }
      }
    } else if (next.status === "completed") {
      handlePomodoroCompleted(next);
    } else if (fromLocalAction && next.status === "idle") {
      opts.showBubble("番茄钟已收起，随时再开启专注喵~", undefined, 2600);
    }
  }

  const onClick = (): void => {
    if (opts.isDisposed()) {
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

  const onContextMenu = (ev: MouseEvent): void => {
    ev.preventDefault();
    ev.stopPropagation();
    if (opts.isDisposed()) {
      return;
    }
    const stopped = stopPomodoroState();
    savePomodoroState(stopped);
    applyPomodoroUpdate(stopped, true);
  };

  pomoPill.addEventListener("click", onClick);
  pomoPill.addEventListener("contextmenu", onContextMenu);

  return {
    element: pomoPill,
    isFocusActive: () => isPomodoroFocusActive(pomoState),
    containsTarget: (target: Node) => pomoPill.contains(target),
    start() {
      renderPomoPill();
      unsubPomo = subscribePomodoroState((next) => {
        if (!opts.isDisposed()) {
          applyPomodoroUpdate(next);
        }
      });
      pomoTickTimer = globalThis.setInterval(() => {
        if (opts.isDisposed() || pomoState.status !== "running") {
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
    },
    dispose() {
      if (pomoTickTimer !== null) {
        globalThis.clearInterval(pomoTickTimer);
        pomoTickTimer = null;
      }
      unsubPomo?.();
      unsubPomo = null;
      pomoPill.removeEventListener("click", onClick);
      pomoPill.removeEventListener("contextmenu", onContextMenu);
    },
  };
}
