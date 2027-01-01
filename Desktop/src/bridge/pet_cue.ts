/**
 * Lightweight same-origin cross-window cue channel (`panel` -> `pet`) via localStorage
 * `storage` events. Keeps the frozen 22-command Rust IPC contract untouched and degrades
 * silently in headless/test environments without `localStorage`.
 */

export const PET_CUE_STORAGE_KEY = "muai.desktop.pet_cue.v1";

export type PetWindowCuePayload =
  | {
      id: string;
      ts: number;
      kind: "random_play";
    }
  | {
      id: string;
      ts: number;
      kind: "chat_keyword";
      text: string;
    }
  | {
      id: string;
      ts: number;
      kind: "budget_check";
      ratio: number;
    }
  | {
      id: string;
      ts: number;
      kind: "memory_approved";
    }
  | {
      id: string;
      ts: number;
      kind: "feed_feedback";
      accepted: boolean;
      food_name: string;
      action_hint?: string;
    };

let cueSeq = 0;

function makeCueId(): string {
  cueSeq += 1;
  return `${Date.now()}-${cueSeq}-${Math.random().toString(36).slice(2, 7)}`;
}

export function emitPetWindowCue(
  cue:
    | { kind: "random_play" }
    | { kind: "chat_keyword"; text: string }
    | { kind: "budget_check"; ratio: number }
    | { kind: "memory_approved" }
    | { kind: "feed_feedback"; accepted: boolean; food_name: string; action_hint?: string },
): void {
  if (typeof window === "undefined" || !window.localStorage) {
    return;
  }
  const envelope: PetWindowCuePayload = {
    ...cue,
    id: makeCueId(),
    ts: Date.now(),
  };
  try {
    window.localStorage.setItem(PET_CUE_STORAGE_KEY, JSON.stringify(envelope));
  } catch {
    // Storage quota or restricted mode degrades silently.
  }
}

export function subscribePetWindowCue(
  handler: (cue: PetWindowCuePayload) => void,
): () => void {
  if (typeof window === "undefined" || typeof window.addEventListener !== "function") {
    return () => {};
  }
  let lastSeenId = "";
  const onStorage = (ev: StorageEvent): void => {
    if (ev.key !== PET_CUE_STORAGE_KEY || !ev.newValue) {
      return;
    }
    try {
      const parsed = JSON.parse(ev.newValue) as PetWindowCuePayload;
      if (!parsed || typeof parsed.id !== "string" || parsed.id === lastSeenId) {
        return;
      }
      // Ignore stale cues older than 15 seconds.
      if (typeof parsed.ts === "number" && Date.now() - parsed.ts > 15_000) {
        return;
      }
      lastSeenId = parsed.id;
      handler(parsed);
    } catch {
      // Malformed storage payload ignored safely.
    }
  };
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener("storage", onStorage);
  };
}
