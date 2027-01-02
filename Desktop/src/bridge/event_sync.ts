import type {
  BackgroundGlint,
  BridgeConnectionState,
  DesktopAffectView,
  DesktopEventEnvelope,
  DesktopStateSnapshot,
  TurnTraceWsSummary,
} from "../types";
import { DESKTOP_VALID_BACKGROUND_GLINTS } from "../types";
import type { DesktopIpcClient, UnlistenFn } from "./tauri_ipc";

export type SyncResyncReason =
  | "initial"
  | "boot_id_changed"
  | "seq_gap"
  | "payload_invalidated"
  | "reconnected"
  | "event_before_snapshot"
  | "manual";

export type EventHandleOutcome =
  | "applied"
  | "ignored_stale"
  | "resync_triggered";

export interface BubbleMessage {
  messageId: string;
  text: string;
  ts: number;
}

export interface ChatReplyPayload {
  ok: boolean;
  send_status: string;
  reply_text: string;
  bubbles: string[];
  message_ids: string[];
  session_id: string;
}

export interface SyncStoreState {
  snapshot: DesktopStateSnapshot | null;
  lastBootId: string | null;
  lastEventSeq: number;
  connected: boolean;
  resyncing: boolean;
  resyncCount: number;
  lastResyncReason: SyncResyncReason | null;
  lastError: string | null;
}

type StateListener = (state: SyncStoreState) => void;
type BubbleListener = (bubble: BubbleMessage) => void;
type ChatReplyListener = (reply: ChatReplyPayload) => void;
type ResyncListener = (reason: SyncResyncReason) => void;
type TurnTracedListener = (summary: TurnTraceWsSummary) => void;

const VALID_GLINT_SET = new Set<string>(DESKTOP_VALID_BACKGROUND_GLINTS);

function isSnapshotLike(
  payload: Record<string, unknown>,
): payload is Record<string, unknown> & DesktopStateSnapshot {
  return (
    payload.protocol_version === 1 &&
    typeof payload.boot_id === "string" &&
    typeof payload.event_seq === "number" &&
    typeof payload.activity_mode === "string" &&
    typeof payload.micro_state === "object" &&
    payload.micro_state !== null
  );
}

function normalizeGlint(value: unknown): BackgroundGlint {
  if (typeof value === "string" && VALID_GLINT_SET.has(value)) {
    return value as BackgroundGlint;
  }
  return "none";
}

export class DesktopSyncStore {
  private readonly ipc: Pick<
    DesktopIpcClient,
    "bridgeGetState" | "onBridgeEvent" | "onBridgeConnection"
  >;
  private snapshot: DesktopStateSnapshot | null = null;
  private lastBootId: string | null = null;
  private lastEventSeq = -1;
  private connected = false;
  private resyncing = false;
  private resyncCount = 0;
  private lastResyncReason: SyncResyncReason | null = null;
  private lastError: string | null = null;

  private inFlightResync: Promise<DesktopStateSnapshot | null> | null = null;
  private queuedResyncReason: SyncResyncReason | null = null;
  private unlisteners: UnlistenFn[] = [];
  private started = false;
  private lifecycleGen = 0;

  private readonly stateListeners = new Set<StateListener>();
  private readonly bubbleListeners = new Set<BubbleListener>();
  private readonly chatReplyListeners = new Set<ChatReplyListener>();
  private readonly resyncListeners = new Set<ResyncListener>();
  private readonly turnTracedListeners = new Set<TurnTracedListener>();

  constructor(
    ipc: Pick<
      DesktopIpcClient,
      "bridgeGetState" | "onBridgeEvent" | "onBridgeConnection"
    >,
  ) {
    this.ipc = ipc;
  }

  getState(): SyncStoreState {
    return {
      snapshot: this.snapshot,
      lastBootId: this.lastBootId,
      lastEventSeq: this.lastEventSeq,
      connected: this.connected,
      resyncing: this.resyncing,
      resyncCount: this.resyncCount,
      lastResyncReason: this.lastResyncReason,
      lastError: this.lastError,
    };
  }

  subscribe(listener: StateListener): UnlistenFn {
    this.stateListeners.add(listener);
    listener(this.getState());
    return () => {
      this.stateListeners.delete(listener);
    };
  }

  onBubble(listener: BubbleListener): UnlistenFn {
    this.bubbleListeners.add(listener);
    return () => {
      this.bubbleListeners.delete(listener);
    };
  }

  onChatReply(listener: ChatReplyListener): UnlistenFn {
    this.chatReplyListeners.add(listener);
    return () => {
      this.chatReplyListeners.delete(listener);
    };
  }

  onResync(listener: ResyncListener): UnlistenFn {
    this.resyncListeners.add(listener);
    return () => {
      this.resyncListeners.delete(listener);
    };
  }

  onTurnTraced(listener: TurnTracedListener): UnlistenFn {
    this.turnTracedListeners.add(listener);
    return () => {
      this.turnTracedListeners.delete(listener);
    };
  }

  async start(): Promise<void> {
    if (this.started) {
      return;
    }
    this.started = true;
    const gen = this.lifecycleGen;

    const unlistenEvent = await this.ipc.onBridgeEvent((envelope) => {
      if (!this.started || gen !== this.lifecycleGen) {
        return;
      }
      this.handleBridgeEvent(envelope);
    });
    if (gen !== this.lifecycleGen || !this.started) {
      unlistenEvent();
      this.clearUnlisteners();
      return;
    }
    this.unlisteners.push(unlistenEvent);

    const unlistenConn = await this.ipc.onBridgeConnection((connState) => {
      if (!this.started || gen !== this.lifecycleGen) {
        return;
      }
      this.handleConnectionEvent(connState);
    });
    if (gen !== this.lifecycleGen || !this.started) {
      unlistenConn();
      this.clearUnlisteners();
      return;
    }
    this.unlisteners.push(unlistenConn);

    if (gen !== this.lifecycleGen || !this.started) {
      this.clearUnlisteners();
      return;
    }
    await this.requestResync("initial");
  }

  stop(): void {
    this.started = false;
    this.lifecycleGen += 1;
    this.queuedResyncReason = null;
    this.resyncing = false;
    this.inFlightResync = null;
    this.clearUnlisteners();
  }

  private clearUnlisteners(): void {
    const existing = this.unlisteners;
    this.unlisteners = [];
    for (const unlisten of existing) {
      unlisten();
    }
  }

  applySnapshot(snapshot: DesktopStateSnapshot): void {
    const sameBoot =
      this.lastBootId !== null && snapshot.boot_id === this.lastBootId;
    if (sameBoot && snapshot.event_seq < this.lastEventSeq) {
      return;
    }
    this.snapshot = snapshot;
    this.lastBootId = snapshot.boot_id;
    this.lastEventSeq = snapshot.event_seq;
    this.connected = true;
    this.lastError = null;
    this.notifyState();
  }

  requestResync(reason: SyncResyncReason): Promise<DesktopStateSnapshot | null> {
    if (this.inFlightResync) {
      this.queuedResyncReason = reason;
      return this.inFlightResync;
    }

    const gen = this.lifecycleGen;

    const execute = async (
      currentReason: SyncResyncReason,
    ): Promise<DesktopStateSnapshot | null> => {
      if (gen !== this.lifecycleGen) {
        return null;
      }
      this.resyncing = true;
      this.resyncCount += 1;
      this.lastResyncReason = currentReason;
      for (const listener of [...this.resyncListeners]) {
        if (gen !== this.lifecycleGen) {
          return null;
        }
        listener(currentReason);
      }
      if (gen !== this.lifecycleGen) {
        return null;
      }
      this.notifyState();
      if (gen !== this.lifecycleGen) {
        return null;
      }

      let latest: DesktopStateSnapshot | null = null;
      try {
        latest = await this.ipc.bridgeGetState();
        if (gen !== this.lifecycleGen) {
          return null;
        }
        this.applySnapshot(latest);
      } catch (err) {
        if (gen !== this.lifecycleGen) {
          return null;
        }
        this.lastError = err instanceof Error ? err.message : String(err);
        this.notifyState();
      } finally {
        if (gen === this.lifecycleGen) {
          this.resyncing = false;
          this.notifyState();
        }
      }

      if (gen !== this.lifecycleGen) {
        this.queuedResyncReason = null;
        return null;
      }

      const followUp = this.queuedResyncReason;
      this.queuedResyncReason = null;
      if (followUp !== null) {
        return execute(followUp);
      }
      return latest;
    };

    let resolveOuter!: (value: DesktopStateSnapshot | null) => void;
    let rejectOuter!: (reason?: unknown) => void;
    const outerPromise = new Promise<DesktopStateSnapshot | null>(
      (resolve, reject) => {
        resolveOuter = resolve;
        rejectOuter = reject;
      },
    );
    this.inFlightResync = outerPromise;

    const clearInFlight = (): void => {
      if (gen === this.lifecycleGen && this.inFlightResync === outerPromise) {
        this.inFlightResync = null;
      }
    };

    execute(reason).then(
      (result) => {
        clearInFlight();
        resolveOuter(result);
      },
      (err) => {
        clearInFlight();
        rejectOuter(err);
      },
    );

    return outerPromise;
  }

  handleConnectionEvent(connState: BridgeConnectionState): void {
    const wasConnected = this.connected;
    this.connected = Boolean(connState.connected);
    this.notifyState();

    if (connState.connected) {
      const bootChanged =
        typeof connState.boot_id === "string" &&
        connState.boot_id.length > 0 &&
        this.lastBootId !== null &&
        connState.boot_id !== this.lastBootId;
      if (!wasConnected || bootChanged || this.snapshot === null) {
        void this.requestResync(
          bootChanged ? "boot_id_changed" : "reconnected",
        );
      }
    }
  }

  handleBridgeEvent(envelope: DesktopEventEnvelope): EventHandleOutcome {
    if (this.snapshot === null || this.lastBootId === null) {
      void this.requestResync("event_before_snapshot");
      return "resync_triggered";
    }

    if (envelope.boot_id !== this.lastBootId) {
      void this.requestResync("boot_id_changed");
      return "resync_triggered";
    }

    if (envelope.event_seq <= this.lastEventSeq) {
      return "ignored_stale";
    }

    if (envelope.event_seq > this.lastEventSeq + 1) {
      void this.requestResync("seq_gap");
      return "resync_triggered";
    }

    this.lastEventSeq = envelope.event_seq;
    const payload = envelope.payload ?? {};

    switch (envelope.type) {
      case "state_updated": {
        if (payload.invalidated === true) {
          void this.requestResync("payload_invalidated");
          return "resync_triggered";
        }
        if (isSnapshotLike(payload)) {
          this.snapshot = {
            ...payload,
            boot_id: envelope.boot_id,
            event_seq: envelope.event_seq,
          };
          this.notifyState();
        } else {
          void this.requestResync("payload_invalidated");
          return "resync_triggered";
        }
        return "applied";
      }

      case "affect_changed": {
        const nextAffect = payload as unknown as DesktopAffectView;
        const firstActive = Array.isArray(nextAffect.active_items)
          ? nextAffect.active_items[0]
          : undefined;
        this.snapshot = {
          ...this.snapshot,
          event_seq: envelope.event_seq,
          affect: nextAffect,
          micro_state: {
            ...this.snapshot.micro_state,
            mood_flavor: firstActive ? firstActive.flavor_id : "neutral",
          },
          updated_at: envelope.ts || this.snapshot.updated_at,
        };
        this.notifyState();
        return "applied";
      }

      case "pending_memory_changed": {
        const count =
          typeof payload.pending_approval_count === "number" &&
          Number.isFinite(payload.pending_approval_count)
            ? Math.max(0, Math.trunc(payload.pending_approval_count))
            : this.snapshot.pending_approval_count;
        const nextGlint: BackgroundGlint =
          this.snapshot.micro_state.is_sleeping
            ? "none"
            : count > 0 && this.snapshot.background_glint === "none"
              ? "approval"
              : count === 0 && this.snapshot.background_glint === "approval"
                ? "none"
                : this.snapshot.background_glint;
        this.snapshot = {
          ...this.snapshot,
          event_seq: envelope.event_seq,
          pending_approval_count: count,
          background_glint: nextGlint,
          micro_state: {
            ...this.snapshot.micro_state,
            pending_approval_count: count,
            background_glint: nextGlint,
          },
          updated_at: envelope.ts || this.snapshot.updated_at,
        };
        this.notifyState();
        return "applied";
      }

      case "background_activity": {
        const rawActivity = normalizeGlint(payload.activity);
        const nextGlint: BackgroundGlint =
          this.snapshot.micro_state.is_sleeping
            ? "none"
            : rawActivity === "none" && this.snapshot.pending_approval_count > 0
              ? "approval"
              : rawActivity;
        this.snapshot = {
          ...this.snapshot,
          event_seq: envelope.event_seq,
          background_glint: nextGlint,
          micro_state: {
            ...this.snapshot.micro_state,
            background_glint: nextGlint,
          },
          updated_at: envelope.ts || this.snapshot.updated_at,
        };
        this.notifyState();
        return "applied";
      }

      case "chat_bubble": {
        const text = typeof payload.text === "string" ? payload.text.trim() : "";
        const messageId =
          typeof payload.message_id === "string"
            ? payload.message_id
            : `bubble:${envelope.event_seq}`;
        this.snapshot = {
          ...this.snapshot,
          event_seq: envelope.event_seq,
          updated_at: envelope.ts || this.snapshot.updated_at,
        };
        this.notifyState();
        if (text) {
          const msg: BubbleMessage = {
            messageId,
            text,
            ts: envelope.ts,
          };
          for (const listener of [...this.bubbleListeners]) {
            listener(msg);
          }
        }
        return "applied";
      }

      case "chat_reply": {
        const reply: ChatReplyPayload = {
          ok: Boolean(payload.ok),
          send_status:
            typeof payload.send_status === "string"
              ? payload.send_status
              : "sent",
          reply_text:
            typeof payload.reply_text === "string" ? payload.reply_text : "",
          bubbles: Array.isArray(payload.bubbles)
            ? payload.bubbles.filter((x): x is string => typeof x === "string")
            : [],
          message_ids: Array.isArray(payload.message_ids)
            ? payload.message_ids.filter(
                (x): x is string => typeof x === "string",
              )
            : [],
          session_id:
            typeof payload.session_id === "string"
              ? payload.session_id
              : "desktop:dm:owner",
        };
        this.snapshot = {
          ...this.snapshot,
          event_seq: envelope.event_seq,
          updated_at: envelope.ts || this.snapshot.updated_at,
        };
        this.notifyState();
        for (const listener of [...this.chatReplyListeners]) {
          listener(reply);
        }
        return "applied";
      }

      case "turn_traced": {
        this.snapshot = {
          ...this.snapshot,
          event_seq: envelope.event_seq,
          updated_at: envelope.ts || this.snapshot.updated_at,
        };
        this.notifyState();
        const traceId =
          typeof payload.trace_id === "string" ? payload.trace_id : "";
        if (traceId) {
          const summary: TurnTraceWsSummary = {
            trace_id: traceId,
            session_kind:
              typeof payload.session_kind === "string"
                ? payload.session_kind
                : "group",
            send_outcome:
              typeof payload.send_outcome === "string"
                ? payload.send_outcome
                : "SKIPPED",
            total_ms:
              typeof payload.total_ms === "number" &&
              Number.isFinite(payload.total_ms)
                ? payload.total_ms
                : 0,
          };
          for (const listener of [...this.turnTracedListeners]) {
            listener(summary);
          }
        }
        return "applied";
      }

      case "shutdown": {
        this.connected = false;
        this.snapshot = {
          ...this.snapshot,
          event_seq: envelope.event_seq,
        };
        this.notifyState();
        return "applied";
      }

      default: {
        this.snapshot = {
          ...this.snapshot,
          event_seq: envelope.event_seq,
        };
        this.notifyState();
        return "applied";
      }
    }
  }

  private notifyState(): void {
    const view = this.getState();
    for (const listener of [...this.stateListeners]) {
      listener(view);
    }
  }
}
