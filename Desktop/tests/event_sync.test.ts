import { describe, expect, it, vi } from "vitest";
import {
  DesktopSyncStore,
  type SyncResyncReason,
} from "../src/bridge/event_sync";
import { createOfflineMockSnapshot } from "../src/bridge/tauri_ipc";
import type {
  BridgeConnectionState,
  DesktopEventEnvelope,
  DesktopStateSnapshot,
} from "../src/types";

function makeHarness(initialSnapshots: DesktopStateSnapshot[]) {
  let eventHandler: ((env: DesktopEventEnvelope) => void) | null = null;
  let connHandler: ((state: BridgeConnectionState) => void) | null = null;
  let callIndex = 0;

  const bridgeGetState = vi.fn(async () => {
    const snap =
      initialSnapshots[Math.min(callIndex, initialSnapshots.length - 1)];
    callIndex += 1;
    return snap;
  });

  const store = new DesktopSyncStore({
    bridgeGetState,
    async onBridgeEvent(handler) {
      eventHandler = handler;
      return () => {
        eventHandler = null;
      };
    },
    async onBridgeConnection(handler) {
      connHandler = handler;
      return () => {
        connHandler = null;
      };
    },
  });

  return {
    store,
    bridgeGetState,
    emitEvent(env: DesktopEventEnvelope) {
      eventHandler?.(env);
    },
    emitConn(state: BridgeConnectionState) {
      connHandler?.(state);
    },
  };
}

describe("DesktopSyncStore event ordering and resync", () => {
  it("ignores stale/duplicate event_seq and applies contiguous incremental events", async () => {
    const snap0 = createOfflineMockSnapshot({ boot_id: "boot-1", event_seq: 10 });
    const { store, bridgeGetState } = makeHarness([snap0]);
    const bubbles: string[] = [];
    store.onBubble((b) => bubbles.push(b.text));

    await store.start();
    expect(bridgeGetState).toHaveBeenCalledTimes(1);
    expect(store.getState().lastBootId).toBe("boot-1");
    expect(store.getState().lastEventSeq).toBe(10);

    // Duplicate & older event_seq must be ignored without resync
    expect(
      store.handleBridgeEvent({
        protocol_version: 1,
        boot_id: "boot-1",
        event_seq: 10,
        type: "chat_bubble",
        ts: 100,
        payload: { message_id: "m0", text: "dup" },
      }),
    ).toBe("ignored_stale");
    expect(
      store.handleBridgeEvent({
        protocol_version: 1,
        boot_id: "boot-1",
        event_seq: 9,
        type: "chat_bubble",
        ts: 99,
        payload: { message_id: "m-old", text: "old" },
      }),
    ).toBe("ignored_stale");
    expect(bubbles).toEqual([]);
    expect(bridgeGetState).toHaveBeenCalledTimes(1);

    // Contiguous seq 11 applies cleanly
    expect(
      store.handleBridgeEvent({
        protocol_version: 1,
        boot_id: "boot-1",
        event_seq: 11,
        type: "chat_bubble",
        ts: 101,
        payload: { message_id: "m1", text: "你好呀" },
      }),
    ).toBe("applied");
    expect(bubbles).toEqual(["你好呀"]);
    expect(store.getState().lastEventSeq).toBe(11);

    // Contiguous seq 12 pending_memory_changed updates pending count & glint
    expect(
      store.handleBridgeEvent({
        protocol_version: 1,
        boot_id: "boot-1",
        event_seq: 12,
        type: "pending_memory_changed",
        ts: 102,
        payload: { pending_approval_count: 3 },
      }),
    ).toBe("applied");
    expect(store.getState().snapshot?.pending_approval_count).toBe(3);
    expect(store.getState().snapshot?.background_glint).toBe("approval");
    expect(bridgeGetState).toHaveBeenCalledTimes(1);

    // Contiguous seq 13 turn_traced notifies onTurnTraced listeners without resync
    const traced: Array<{ trace_id: string; send_outcome: string; total_ms: number }> = [];
    const unsubTraced = store.onTurnTraced((s) => traced.push(s));
    expect(
      store.handleBridgeEvent({
        protocol_version: 1,
        boot_id: "boot-1",
        event_seq: 13,
        type: "turn_traced",
        ts: 103,
        payload: {
          trace_id: "tr_abc123",
          session_kind: "owner_private",
          send_outcome: "SENT",
          total_ms: 85.4,
        },
      }),
    ).toBe("applied");
    expect(store.getState().lastEventSeq).toBe(13);
    expect(traced).toEqual([
      {
        trace_id: "tr_abc123",
        session_kind: "owner_private",
        send_outcome: "SENT",
        total_ms: 85.4,
      },
    ]);
    expect(bridgeGetState).toHaveBeenCalledTimes(1);
    unsubTraced();

    store.stop();
  });

  it("triggers resync on boot_id change, seq gap, payload invalidation, reconnect, and pre-snapshot event", async () => {
    const reasons: SyncResyncReason[] = [];
    const snapA = createOfflineMockSnapshot({ boot_id: "boot-A", event_seq: 5 });
    const snapB = createOfflineMockSnapshot({ boot_id: "boot-B", event_seq: 1 });
    const snapB2 = createOfflineMockSnapshot({ boot_id: "boot-B", event_seq: 8 });
    const snapB3 = createOfflineMockSnapshot({ boot_id: "boot-B", event_seq: 12 });
    const snapB4 = createOfflineMockSnapshot({ boot_id: "boot-B", event_seq: 14 });

    const { store, bridgeGetState } = makeHarness([
      snapA,
      snapB,
      snapB2,
      snapB3,
      snapB4,
    ]);
    store.onResync((r) => reasons.push(r));

    // (e) Event received before initial snapshot
    const preOutcome = store.handleBridgeEvent({
      protocol_version: 1,
      boot_id: "boot-A",
      event_seq: 1,
      type: "background_activity",
      ts: 10,
      payload: { activity: "thinking" },
    });
    expect(preOutcome).toBe("resync_triggered");
    await Promise.resolve();
    await Promise.resolve();
    expect(reasons.at(-1)).toBe("event_before_snapshot");
    expect(store.getState().lastBootId).toBe("boot-A");

    // (a) boot_id change
    expect(
      store.handleBridgeEvent({
        protocol_version: 1,
        boot_id: "boot-B",
        event_seq: 1,
        type: "background_activity",
        ts: 20,
        payload: { activity: "none" },
      }),
    ).toBe("resync_triggered");
    await Promise.resolve();
    await Promise.resolve();
    expect(reasons.at(-1)).toBe("boot_id_changed");
    expect(store.getState().lastBootId).toBe("boot-B");

    // (b) event_seq gap (> lastEventSeq + 1)
    expect(
      store.handleBridgeEvent({
        protocol_version: 1,
        boot_id: "boot-B",
        event_seq: 4,
        type: "background_activity",
        ts: 30,
        payload: { activity: "tool" },
      }),
    ).toBe("resync_triggered");
    await Promise.resolve();
    await Promise.resolve();
    expect(reasons.at(-1)).toBe("seq_gap");
    expect(store.getState().lastEventSeq).toBe(8);

    // (c) state_updated with payload.invalidated === true (64 KiB downgrade)
    expect(
      store.handleBridgeEvent({
        protocol_version: 1,
        boot_id: "boot-B",
        event_seq: 9,
        type: "state_updated",
        ts: 40,
        payload: { invalidated: true, reason: "payload_too_large" },
      }),
    ).toBe("resync_triggered");
    await Promise.resolve();
    await Promise.resolve();
    expect(reasons.at(-1)).toBe("payload_invalidated");
    expect(store.getState().lastEventSeq).toBe(12);

    // (d) reconnect event
    store.handleConnectionEvent({ connected: false, reason: "ws_closed" });
    store.handleConnectionEvent({ connected: true, boot_id: "boot-B" });
    await Promise.resolve();
    await Promise.resolve();
    expect(reasons.at(-1)).toBe("reconnected");
    expect(store.getState().lastEventSeq).toBe(14);
    expect(bridgeGetState).toHaveBeenCalledTimes(5);
  });

  it("deduplicates concurrent in-flight resync requests", async () => {
    let resolveFirst!: (snap: DesktopStateSnapshot) => void;
    let calls = 0;
    const store = new DesktopSyncStore({
      bridgeGetState: vi.fn(() => {
        calls += 1;
        if (calls === 1) {
          return new Promise<DesktopStateSnapshot>((res) => {
            resolveFirst = res;
          });
        }
        return Promise.resolve(
          createOfflineMockSnapshot({ boot_id: "b1", event_seq: 20 }),
        );
      }),
      onBridgeEvent: async () => () => {},
      onBridgeConnection: async () => () => {},
    });

    const p1 = store.requestResync("seq_gap");
    const p2 = store.requestResync("payload_invalidated");
    const p3 = store.requestResync("reconnected");

    expect(calls).toBe(1);
    expect(p1).toBe(p2);
    expect(p2).toBe(p3);

    resolveFirst(createOfflineMockSnapshot({ boot_id: "b1", event_seq: 10 }));
    await p1;

    // Only 1 initial call + 1 coalesced follow-up call (not 3 concurrent calls)
    expect(calls).toBe(2);
    expect(store.getState().lastEventSeq).toBe(20);
  });

  it("ignores late snapshots, suppresses notifications, and cancels queued resyncs after stop()", async () => {
    let resolveInFlight!: (snap: DesktopStateSnapshot) => void;
    const bridgeGetState = vi.fn(
      () =>
        new Promise<DesktopStateSnapshot>((resolve) => {
          resolveInFlight = resolve;
        }),
    );

    const store = new DesktopSyncStore({
      bridgeGetState,
      onBridgeEvent: async () => () => {},
      onBridgeConnection: async () => () => {},
    });

    const resyncPromise = store.requestResync("initial");
    // Queue a follow-up resync while the first is still in flight
    void store.requestResync("seq_gap");
    expect(bridgeGetState).toHaveBeenCalledTimes(1);

    const stateNotifications = vi.fn();
    const unsub = store.subscribe(stateNotifications);
    stateNotifications.mockClear();

    // Stop store while bridgeGetState() is still pending
    store.stop();
    expect(store.getState().resyncing).toBe(false);

    // Late snapshot resolves after stop()
    resolveInFlight(createOfflineMockSnapshot({ boot_id: "late-boot", event_seq: 99 }));
    const res = await resyncPromise;
    expect(res).toBeNull();

    // Late snapshot must NOT be applied, no post-stop notifications, and no follow-up resync
    expect(store.getState().snapshot).toBeNull();
    expect(store.getState().lastBootId).toBeNull();
    expect(stateNotifications).not.toHaveBeenCalled();
    expect(bridgeGetState).toHaveBeenCalledTimes(1);

    unsub();
  });

  it("cleans up late listener registration and skips initial resync if stop() runs mid-start()", async () => {
    const unlistenEvent = vi.fn();
    let resolveListen!: (fn: () => void) => void;
    const bridgeGetState = vi.fn(async () => createOfflineMockSnapshot());

    const store = new DesktopSyncStore({
      bridgeGetState,
      onBridgeEvent: () =>
        new Promise((resolve) => {
          resolveListen = resolve;
        }),
      onBridgeConnection: async () => () => {},
    });

    const startPromise = store.start();
    store.stop();
    resolveListen(unlistenEvent);
    await startPromise;

    expect(unlistenEvent).toHaveBeenCalledTimes(1);
    expect(bridgeGetState).not.toHaveBeenCalled();
  });

  it("prevents concurrent bridgeGetState calls when onResync synchronously re-enters requestResync()", async () => {
    let activeCalls = 0;
    let maxConcurrency = 0;
    let callCount = 0;
    const pendingResolvers: Array<(snap: DesktopStateSnapshot) => void> = [];

    const bridgeGetState = vi.fn(() => {
      callCount += 1;
      activeCalls += 1;
      maxConcurrency = Math.max(maxConcurrency, activeCalls);
      return new Promise<DesktopStateSnapshot>((resolve) => {
        pendingResolvers.push((snap) => {
          activeCalls -= 1;
          resolve(snap);
        });
      });
    });

    const store = new DesktopSyncStore({
      bridgeGetState,
      onBridgeEvent: async () => () => {},
      onBridgeConnection: async () => () => {},
    });

    const observedReasons: SyncResyncReason[] = [];
    let nestedPromise: Promise<DesktopStateSnapshot | null> | null = null;
    let triggeredNested = false;
    store.onResync((reason) => {
      observedReasons.push(reason);
      if (!triggeredNested) {
        triggeredNested = true;
        nestedPromise = store.requestResync("manual");
      }
    });

    const outerPromise = store.requestResync("initial");
    expect(nestedPromise).toBe(outerPromise);
    expect(callCount).toBe(1);
    expect(maxConcurrency).toBe(1);

    // Resolve first call -> queued "manual" follow-up runs sequentially
    pendingResolvers[0](createOfflineMockSnapshot({ boot_id: "b1", event_seq: 1 }));
    await Promise.resolve();
    await Promise.resolve();

    expect(callCount).toBe(2);
    expect(maxConcurrency).toBe(1);
    expect(observedReasons).toEqual(["initial", "manual"]);

    pendingResolvers[1](createOfflineMockSnapshot({ boot_id: "b1", event_seq: 2 }));
    const finalSnap = await outerPromise;
    expect(finalSnap?.event_seq).toBe(2);
    expect(store.getState().lastEventSeq).toBe(2);
    expect(maxConcurrency).toBe(1);
  });

  it("aborts immediately before notifyState and bridgeGetState when onResync synchronously calls stop()", async () => {
    const bridgeGetState = vi.fn(async () =>
      createOfflineMockSnapshot({ boot_id: "should-not-run", event_seq: 1 }),
    );
    const store = new DesktopSyncStore({
      bridgeGetState,
      onBridgeEvent: async () => () => {},
      onBridgeConnection: async () => () => {},
    });

    const subscribeSpy = vi.fn();
    const unsub = store.subscribe(subscribeSpy);
    subscribeSpy.mockClear();

    const secondResyncListener = vi.fn();
    store.onResync(() => {
      store.stop();
    });
    store.onResync(secondResyncListener);

    const result = await store.requestResync("initial");
    expect(result).toBeNull();
    expect(bridgeGetState).not.toHaveBeenCalled();
    expect(subscribeSpy).not.toHaveBeenCalled();
    expect(secondResyncListener).not.toHaveBeenCalled();
    expect(store.getState().resyncing).toBe(false);

    unsub();
  });
});
