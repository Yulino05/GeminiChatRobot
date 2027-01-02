import {
  DesktopIpcClient,
  DesktopSyncStore,
  type UnlistenFn,
} from "../../bridge";
import {
  SupervisorClient,
  filterSupervisorLogs,
  type SupervisorLogItem,
  type SupervisorLogStreamFilter,
} from "../../bridge/supervisor_client";
import type {
  DesktopMemoryDecisionResponse,
  DesktopPrefs,
  EdgeDockSide,
  PanelTab,
} from "../../types";
import {
  DEFAULT_LOG_POLL_MS,
  createInitialPanelState,
  mergeAvailablePacks,
  normalizePanelTab,
  resolvePanelTab,
  type PanelActionContext,
  type PanelBanner,
  type PanelBannerTone,
  type PanelControllerOptions,
  type PanelState,
  type PanelStateListener,
} from "./panel_types";
import { decideMemoryAction, refreshMemoriesAction } from "./actions/memory_actions";
import {
  refreshConfigAndStatusAction,
  refreshDoctorAction,
  refreshLogsAction,
  refreshSupervisorStatusAction,
  resetConfigDraftAction,
  runProcessAction,
  saveConfigAction,
  setConfigDraftValueAction,
} from "./actions/supervisor_actions";
import {
  refreshAvailablePacksAction,
  saveLocalPrefsAction,
  toggleEdgeDockAction,
} from "./actions/prefs_actions";
import {
  refreshTurnTracesAction,
  toggleSelectedTraceAction,
} from "./actions/trace_actions";

export {
  normalizePanelTab,
  resolvePanelTab,
  type PanelBanner,
  type PanelBannerTone,
  type PanelControllerOptions,
  type PanelState,
  type PanelStateListener,
};

export class PanelController {
  private readonly ipc: DesktopIpcClient;
  private readonly syncStore: DesktopSyncStore;
  private readonly supervisor: SupervisorClient;
  private readonly signal?: AbortSignal;
  private readonly logPollIntervalMs: number;
  private readonly actionCtx: PanelActionContext;

  private disposed = false;
  private started = false;
  private opGen = 0;

  private unsubSync: UnlistenFn | null = null;
  private unsubTurnTraced: UnlistenFn | null = null;
  private unlistenPrefs: UnlistenFn | null = null;
  private unlistenPower: UnlistenFn | null = null;
  private logPollTimer: ReturnType<typeof setInterval> | null = null;
  private lastKnownPendingCount: number | null = null;

  private readonly inFlightCandidateIds = new Set<number>();
  private readonly listeners = new Set<PanelStateListener>();
  private state: PanelState;

  private readonly onAbort = (): void => {
    this.dispose();
  };

  constructor(ipc: DesktopIpcClient, options: PanelControllerOptions = {}) {
    this.ipc = ipc;
    this.syncStore = options.syncStore ?? new DesktopSyncStore(ipc);
    this.supervisor = options.supervisor ?? new SupervisorClient(ipc);
    this.signal = options.signal;
    this.logPollIntervalMs = Math.max(
      250,
      options.logPollIntervalMs ?? DEFAULT_LOG_POLL_MS,
    );

    this.state = createInitialPanelState(
      options.initialTab ?? "overview",
      this.syncStore.getState(),
    );

    this.actionCtx = {
      ipc: this.ipc,
      syncStore: this.syncStore,
      supervisor: this.supervisor,
      inFlightCandidateIds: this.inFlightCandidateIds,
      isDisposed: () => this.isDisposed(),
      getOpGen: () => this.opGen,
      getState: () => this.state,
      patchState: (partial) => this.patchState(partial),
    };

    if (this.signal?.aborted) {
      this.disposed = true;
    } else if (this.signal) {
      this.signal.addEventListener("abort", this.onAbort, { once: true });
    }
  }

  isDisposed(): boolean {
    return this.disposed || Boolean(this.signal?.aborted);
  }

  getState(): PanelState {
    return this.state;
  }

  getFilteredLogs(): SupervisorLogItem[] {
    return filterSupervisorLogs(
      this.state.logs,
      this.state.logStreamFilter,
      this.state.logKeyword,
    );
  }

  subscribe(listener: PanelStateListener): UnlistenFn {
    if (this.isDisposed()) {
      return () => {};
    }
    this.listeners.add(listener);
    listener(this.state);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private patchState(partial: Partial<PanelState>): void {
    if (this.isDisposed()) {
      return;
    }
    this.state = { ...this.state, ...partial };
    for (const listener of [...this.listeners]) {
      if (this.isDisposed()) {
        return;
      }
      listener(this.state);
    }
  }

  async start(): Promise<void> {
    if (this.started || this.isDisposed()) {
      if (this.isDisposed()) {
        this.dispose();
      }
      return;
    }
    this.started = true;
    const gen = this.opGen;

    try {
      const loadedPrefs = await this.ipc.prefsLoad();
      if (this.isDisposed() || gen !== this.opGen) {
        this.dispose();
        return;
      }
      this.patchState({
        prefs: loadedPrefs,
        availablePacks: mergeAvailablePacks(
          this.state.availablePacks,
          loadedPrefs.pack_id,
        ),
      });
    } catch {
      if (this.isDisposed() || gen !== this.opGen) {
        this.dispose();
        return;
      }
    }

    try {
      const power = await this.ipc.powerGetGuardState();
      if (this.isDisposed() || gen !== this.opGen) {
        this.dispose();
        return;
      }
      this.patchState({ powerState: power });
    } catch {
      if (this.isDisposed() || gen !== this.opGen) {
        this.dispose();
        return;
      }
    }

    await this.refreshAvailablePacks(this.state.prefs.pack_id);
    if (this.isDisposed() || gen !== this.opGen) {
      this.dispose();
      return;
    }

    this.unsubSync = this.syncStore.subscribe((syncState) => {
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      const nextCount = syncState.snapshot?.pending_approval_count ?? null;
      const countChanged =
        nextCount !== null &&
        this.lastKnownPendingCount !== null &&
        nextCount !== this.lastKnownPendingCount;
      this.lastKnownPendingCount = nextCount;
      this.patchState({ sync: syncState });
      if (countChanged && this.state.activeTab === "memory") {
        void this.refreshMemories();
      }
    });

    this.unsubTurnTraced = this.syncStore.onTurnTraced(() => {
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      if (
        (this.state.activeTab === "config" || this.state.activeTab === "logs") &&
        !this.state.turnTracesLoading
      ) {
        void this.refreshTurnTraces();
      }
    });

    const prefsUnsub = await this.ipc.onPrefsChanged((nextPrefs) => {
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      this.patchState({
        prefs: nextPrefs,
        availablePacks: mergeAvailablePacks(
          this.state.availablePacks,
          nextPrefs.pack_id,
        ),
      });
    });
    if (this.isDisposed() || gen !== this.opGen) {
      prefsUnsub();
      this.dispose();
      return;
    }
    this.unlistenPrefs = prefsUnsub;

    const powerUnsub = await this.ipc.onPowerState((nextPower) => {
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      this.patchState({ powerState: nextPower });
    });
    if (this.isDisposed() || gen !== this.opGen) {
      powerUnsub();
      this.dispose();
      return;
    }
    this.unlistenPower = powerUnsub;

    await this.syncStore.start();
    if (this.isDisposed() || gen !== this.opGen) {
      this.dispose();
      return;
    }

    this.syncLogPollingTimer();
    await this.loadActiveTabData(this.state.activeTab);
  }

  dispose(): void {
    if (this.disposed) {
      return;
    }
    this.disposed = true;
    this.opGen += 1;
    this.signal?.removeEventListener("abort", this.onAbort);
    this.stopLogPollingTimer();
    this.unsubSync?.();
    this.unsubSync = null;
    this.unsubTurnTraced?.();
    this.unsubTurnTraced = null;
    this.unlistenPrefs?.();
    this.unlistenPrefs = null;
    this.unlistenPower?.();
    this.unlistenPower = null;
    this.syncStore.stop();
    this.inFlightCandidateIds.clear();
    this.listeners.clear();
  }

  setActiveTab(tab: PanelTab): void {
    if (this.isDisposed()) {
      return;
    }
    const normalized = normalizePanelTab(tab);
    const changed = normalized !== this.state.activeTab;
    this.patchState({ activeTab: normalized });
    this.syncLogPollingTimer();
    if (changed || normalized !== "overview") {
      void this.loadActiveTabData(normalized);
    }
  }

  private async loadActiveTabData(tab: PanelTab): Promise<void> {
    if (this.isDisposed()) {
      return;
    }
    if (tab === "memory") {
      await this.refreshMemories();
    } else if (tab === "models") {
      await this.refreshConfigAndStatus();
    } else if (tab === "config") {
      await Promise.all([
        this.refreshConfigAndStatus(),
        this.refreshLogs(),
        this.refreshDoctor(),
        this.refreshTurnTraces(),
      ]);
    } else if (tab === "logs") {
      await Promise.all([
        this.refreshLogs(),
        this.refreshDoctor(),
        this.refreshTurnTraces(),
      ]);
    } else if (tab === "settings") {
      await this.refreshAvailablePacks(this.state.prefs.pack_id);
    }
  }

  async manualResync(): Promise<void> {
    if (this.isDisposed()) {
      return;
    }
    await this.syncStore.requestResync("manual");
  }

  // Memory Approval
  refreshMemories(limit = 20): Promise<void> { return refreshMemoriesAction(this.actionCtx, limit); }
  approveMemory(candidateId: number): Promise<DesktopMemoryDecisionResponse | null> { return decideMemoryAction(this.actionCtx, "approve", candidateId); }
  rejectMemory(candidateId: number): Promise<DesktopMemoryDecisionResponse | null> { return decideMemoryAction(this.actionCtx, "reject", candidateId); }

  // Whitelisted Safe Config & Process Control
  refreshConfigAndStatus(): Promise<void> { return refreshConfigAndStatusAction(this.actionCtx); }
  refreshSupervisorStatus(): Promise<void> { return refreshSupervisorStatusAction(this.actionCtx); }
  setConfigDraftValue(key: string, value: string): void { setConfigDraftValueAction(this.actionCtx, key, value); }
  resetConfigDraft(): void { resetConfigDraftAction(this.actionCtx); }
  saveConfig(): Promise<boolean> { return saveConfigAction(this.actionCtx); }
  startCore(): Promise<boolean> { return runProcessAction(this.actionCtx, "start", () => this.supervisor.startCore()); }
  stopCore(): Promise<boolean> { return runProcessAction(this.actionCtx, "stop", () => this.supervisor.stopCore()); }
  restartCore(): Promise<boolean> { return runProcessAction(this.actionCtx, "restart", () => this.supervisor.restartCore()); }
  recoverFailedCore(): Promise<boolean> { return runProcessAction(this.actionCtx, "recover", () => this.supervisor.recoverFromFailed()); }

  // Redacted Logs & Doctor Summary
  refreshLogs(): Promise<void> { return refreshLogsAction(this.actionCtx); }

  setLogStreamFilter(filter: SupervisorLogStreamFilter): void {
    if (this.isDisposed()) {
      return;
    }
    this.patchState({ logStreamFilter: filter });
  }

  setLogKeyword(keyword: string): void {
    if (this.isDisposed()) {
      return;
    }
    this.patchState({ logKeyword: keyword });
  }

  setLogAutoPoll(enabled: boolean): void {
    if (this.isDisposed()) {
      return;
    }
    this.patchState({ logAutoPoll: enabled });
    this.syncLogPollingTimer();
  }

  private syncLogPollingTimer(): void {
    this.stopLogPollingTimer();
    if (
      this.isDisposed() ||
      this.state.activeTab !== "logs" ||
      !this.state.logAutoPoll
    ) {
      return;
    }
    this.logPollTimer = setInterval(() => {
      if (this.isDisposed() || this.state.activeTab !== "logs") {
        this.stopLogPollingTimer();
        return;
      }
      void this.refreshLogs();
    }, this.logPollIntervalMs);
  }

  private stopLogPollingTimer(): void {
    if (this.logPollTimer !== null) {
      clearInterval(this.logPollTimer);
      this.logPollTimer = null;
    }
  }

  refreshDoctor(): Promise<void> { return refreshDoctorAction(this.actionCtx); }

  // Read-only Turn Trace
  refreshTurnTraces(limit = 50): Promise<void> { return refreshTurnTracesAction(this.actionCtx, limit); }
  toggleSelectedTrace(traceId: string): void { toggleSelectedTraceAction(this.actionCtx, traceId); }

  // Desktop Local Settings
  refreshAvailablePacks(packId?: string): Promise<void> { return refreshAvailablePacksAction(this.actionCtx, packId); }
  saveLocalPrefs(patch: Partial<DesktopPrefs>): Promise<boolean> { return saveLocalPrefsAction(this.actionCtx, patch); }
  toggleEdgeDock(side?: EdgeDockSide): Promise<void> { return toggleEdgeDockAction(this.actionCtx, side); }
}
