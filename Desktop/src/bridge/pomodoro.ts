/**
 * Pure frontend 0-Token Pomodoro timer state machine + same-origin cross-window sync.
 * Zero Python backend dependency; survives panel close because the pet window ticks it independently.
 */

export const POMODORO_STORAGE_KEY = "muai.desktop.pomodoro.v1";

export type PomodoroStatus = "idle" | "running" | "paused" | "completed";
export type PomodoroKind = "focus" | "break";

export interface PomodoroPreset {
  id: string;
  label: string;
  shortLabel: string;
  minutes: number;
  kind: PomodoroKind;
}

export const POMODORO_PRESETS: readonly PomodoroPreset[] = [
  { id: "focus_25", label: "25m 专注", shortLabel: "专注", minutes: 25, kind: "focus" },
  { id: "focus_45", label: "45m 深度", shortLabel: "深度", minutes: 45, kind: "focus" },
  { id: "focus_15", label: "15m 冲刺", shortLabel: "冲刺", minutes: 15, kind: "focus" },
  { id: "break_5", label: "5m 休息", shortLabel: "休息", minutes: 5, kind: "break" },
] as const;

export interface PomodoroState {
  status: PomodoroStatus;
  kind: PomodoroKind;
  label: string;
  durationSec: number;
  remainingSec: number;
  endAtMs: number | null;
  startedAtMs: number | null;
  completedAtMs: number | null;
  sessionId: string;
}

let pomoSeq = 0;

function makeSessionId(nowMs: number): string {
  pomoSeq += 1;
  return `pomo-${nowMs}-${pomoSeq}`;
}

export function createIdlePomodoroState(): PomodoroState {
  return {
    status: "idle",
    kind: "focus",
    label: "",
    durationSec: 0,
    remainingSec: 0,
    endAtMs: null,
    startedAtMs: null,
    completedAtMs: null,
    sessionId: "",
  };
}

export function startPomodoroState(
  preset: PomodoroPreset,
  nowMs: number = Date.now(),
): PomodoroState {
  const durationSec = Math.max(1, Math.round(preset.minutes * 60));
  return {
    status: "running",
    kind: preset.kind,
    label: preset.shortLabel,
    durationSec,
    remainingSec: durationSec,
    endAtMs: nowMs + durationSec * 1000,
    startedAtMs: nowMs,
    completedAtMs: null,
    sessionId: makeSessionId(nowMs),
  };
}

export function getPomodoroRemainingSec(
  state: PomodoroState,
  nowMs: number = Date.now(),
): number {
  if (state.status === "idle" || state.status === "completed") {
    return 0;
  }
  if (state.status === "paused") {
    return Math.max(0, Math.round(state.remainingSec));
  }
  if (typeof state.endAtMs === "number" && Number.isFinite(state.endAtMs)) {
    const diffMs = state.endAtMs - nowMs;
    if (diffMs <= 0) {
      return 0;
    }
    return Math.ceil(diffMs / 1000);
  }
  return Math.max(0, Math.round(state.remainingSec));
}

export function pausePomodoroState(
  state: PomodoroState,
  nowMs: number = Date.now(),
): PomodoroState {
  if (state.status !== "running") {
    return state;
  }
  const remaining = getPomodoroRemainingSec(state, nowMs);
  if (remaining <= 0) {
    return {
      ...state,
      status: "completed",
      remainingSec: 0,
      endAtMs: null,
      completedAtMs: nowMs,
    };
  }
  return {
    ...state,
    status: "paused",
    remainingSec: remaining,
    endAtMs: null,
  };
}

export function resumePomodoroState(
  state: PomodoroState,
  nowMs: number = Date.now(),
): PomodoroState {
  if (state.status !== "paused") {
    return state;
  }
  const remaining = Math.max(1, Math.round(state.remainingSec));
  return {
    ...state,
    status: "running",
    remainingSec: remaining,
    endAtMs: nowMs + remaining * 1000,
  };
}

export function stopPomodoroState(): PomodoroState {
  return createIdlePomodoroState();
}

export function tickPomodoroState(
  state: PomodoroState,
  nowMs: number = Date.now(),
): { state: PomodoroState; justCompleted: boolean } {
  if (state.status !== "running") {
    return { state, justCompleted: false };
  }
  const remaining = getPomodoroRemainingSec(state, nowMs);
  if (remaining <= 0) {
    return {
      state: {
        ...state,
        status: "completed",
        remainingSec: 0,
        endAtMs: null,
        completedAtMs: nowMs,
      },
      justCompleted: true,
    };
  }
  if (remaining === state.remainingSec) {
    return { state, justCompleted: false };
  }
  return {
    state: {
      ...state,
      remainingSec: remaining,
    },
    justCompleted: false,
  };
}

export function formatPomodoroClock(totalSeconds: number): string {
  const safe = Math.max(0, Math.floor(Number.isFinite(totalSeconds) ? totalSeconds : 0));
  const mins = Math.floor(safe / 60);
  const secs = safe % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export function isPomodoroFocusActive(state: PomodoroState): boolean {
  return state.status === "running" && state.kind === "focus";
}

function sanitizePomodoroState(raw: unknown): PomodoroState {
  if (!raw || typeof raw !== "object") {
    return createIdlePomodoroState();
  }
  const obj = raw as Record<string, unknown>;
  const status = obj.status;
  if (
    status !== "idle" &&
    status !== "running" &&
    status !== "paused" &&
    status !== "completed"
  ) {
    return createIdlePomodoroState();
  }
  const kind: PomodoroKind = obj.kind === "break" ? "break" : "focus";
  const label = typeof obj.label === "string" ? obj.label.slice(0, 16) : "";
  const durationSec =
    typeof obj.durationSec === "number" && Number.isFinite(obj.durationSec)
      ? Math.max(0, Math.round(obj.durationSec))
      : 0;
  const remainingSec =
    typeof obj.remainingSec === "number" && Number.isFinite(obj.remainingSec)
      ? Math.max(0, Math.round(obj.remainingSec))
      : 0;
  const endAtMs =
    typeof obj.endAtMs === "number" && Number.isFinite(obj.endAtMs)
      ? obj.endAtMs
      : null;
  const startedAtMs =
    typeof obj.startedAtMs === "number" && Number.isFinite(obj.startedAtMs)
      ? obj.startedAtMs
      : null;
  const completedAtMs =
    typeof obj.completedAtMs === "number" && Number.isFinite(obj.completedAtMs)
      ? obj.completedAtMs
      : null;
  const sessionId = typeof obj.sessionId === "string" ? obj.sessionId : "";

  return {
    status,
    kind,
    label,
    durationSec,
    remainingSec,
    endAtMs,
    startedAtMs,
    completedAtMs,
    sessionId,
  };
}

const localSubscribers = new Set<(state: PomodoroState) => void>();

export function loadPomodoroState(): PomodoroState {
  if (typeof window === "undefined" || !window.localStorage) {
    return createIdlePomodoroState();
  }
  try {
    const raw = window.localStorage.getItem(POMODORO_STORAGE_KEY);
    if (!raw) {
      return createIdlePomodoroState();
    }
    return sanitizePomodoroState(JSON.parse(raw));
  } catch {
    return createIdlePomodoroState();
  }
}

export function savePomodoroState(state: PomodoroState): void {
  if (typeof window !== "undefined" && window.localStorage) {
    try {
      window.localStorage.setItem(POMODORO_STORAGE_KEY, JSON.stringify(state));
    } catch {
      // Ignore storage write errors in restricted modes.
    }
  }
  for (const listener of localSubscribers) {
    try {
      listener(state);
    } catch {
      // Isolate subscriber errors.
    }
  }
}

export function subscribePomodoroState(
  handler: (state: PomodoroState) => void,
): () => void {
  localSubscribers.add(handler);
  let onStorage: ((ev: StorageEvent) => void) | null = null;
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    onStorage = (ev: StorageEvent) => {
      if (ev.key !== POMODORO_STORAGE_KEY) {
        return;
      }
      if (!ev.newValue) {
        handler(createIdlePomodoroState());
        return;
      }
      try {
        handler(sanitizePomodoroState(JSON.parse(ev.newValue)));
      } catch {
        // Ignore malformed storage data.
      }
    };
    window.addEventListener("storage", onStorage);
  }
  return () => {
    localSubscribers.delete(handler);
    if (
      onStorage &&
      typeof window !== "undefined" &&
      typeof window.removeEventListener === "function"
    ) {
      window.removeEventListener("storage", onStorage);
    }
  };
}
