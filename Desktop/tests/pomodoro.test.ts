import { describe, expect, it } from "vitest";
import {
  POMODORO_PRESETS,
  POMODORO_STORAGE_KEY,
  createIdlePomodoroState,
  formatPomodoroClock,
  getPomodoroRemainingSec,
  isPomodoroFocusActive,
  loadPomodoroState,
  pausePomodoroState,
  resumePomodoroState,
  savePomodoroState,
  startPomodoroState,
  stopPomodoroState,
  tickPomodoroState,
} from "../src/bridge/pomodoro";

describe("Pomodoro pure state machine & formatting", () => {
  it("supports all 4 presets, pause/resume without drift, completion once, and stop reset", () => {
    expect(POMODORO_PRESETS.map((p) => p.minutes)).toEqual([25, 45, 15, 5]);

    const t0 = 1_700_000_000_000;
    const focus25 = POMODORO_PRESETS[0];
    let state = startPomodoroState(focus25, t0);
    expect(state.status).toBe("running");
    expect(state.kind).toBe("focus");
    expect(state.durationSec).toBe(1500);
    expect(isPomodoroFocusActive(state)).toBe(true);
    expect(formatPomodoroClock(getPomodoroRemainingSec(state, t0))).toBe("25:00");

    // Advance 65 seconds -> 23:55 remaining
    const t1 = t0 + 65_000;
    expect(formatPomodoroClock(getPomodoroRemainingSec(state, t1))).toBe("23:55");

    // Pause freezes remaining time even if 10 minutes pass while paused
    state = pausePomodoroState(state, t1);
    expect(state.status).toBe("paused");
    expect(isPomodoroFocusActive(state)).toBe(false);
    expect(getPomodoroRemainingSec(state, t1 + 600_000)).toBe(1435);

    // Resume recalculates endAtMs from frozen remainingSec
    const t2 = t1 + 600_000;
    state = resumePomodoroState(state, t2);
    expect(state.status).toBe("running");
    expect(getPomodoroRemainingSec(state, t2 + 35_000)).toBe(1400);

    // Tick before deadline updates remainingSec without completing
    const mid = tickPomodoroState(state, t2 + 35_000);
    expect(mid.justCompleted).toBe(false);
    expect(mid.state.status).toBe("running");
    expect(mid.state.remainingSec).toBe(1400);

    // Tick at or past deadline completes exactly once
    const done = tickPomodoroState(mid.state, t2 + 1_435_000);
    expect(done.justCompleted).toBe(true);
    expect(done.state.status).toBe("completed");
    expect(done.state.remainingSec).toBe(0);
    expect(formatPomodoroClock(done.state.remainingSec)).toBe("00:00");

    // Subsequent ticks on completed state never fire justCompleted again
    const afterDone = tickPomodoroState(done.state, t2 + 1_440_000);
    expect(afterDone.justCompleted).toBe(false);
    expect(afterDone.state.status).toBe("completed");

    // Stop resets cleanly to idle
    const stopped = stopPomodoroState();
    expect(stopped).toEqual(createIdlePomodoroState());

    // Break preset is not treated as focus active
    const breakState = startPomodoroState(POMODORO_PRESETS[3], t0);
    expect(breakState.kind).toBe("break");
    expect(isPomodoroFocusActive(breakState)).toBe(false);
  });

  it("persists and recovers cleanly from localStorage", () => {
    const store = new Map<string, string>();
    const origWin = globalThis.window;
    (globalThis as unknown as { window: unknown }).window = {
      localStorage: {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => store.set(k, v),
      },
    };
    try {
      const started = startPomodoroState(POMODORO_PRESETS[2], 500_000);
      savePomodoroState(started);
      expect(store.has(POMODORO_STORAGE_KEY)).toBe(true);
      const loaded = loadPomodoroState();
      expect(loaded.status).toBe("running");
      expect(loaded.durationSec).toBe(900);
      expect(loaded.sessionId).toBe(started.sessionId);

      // Corrupt JSON falls back safely to idle
      store.set(POMODORO_STORAGE_KEY, "{broken");
      expect(loadPomodoroState().status).toBe("idle");
    } finally {
      (globalThis as unknown as { window: unknown }).window = origWin;
    }
  });
});
