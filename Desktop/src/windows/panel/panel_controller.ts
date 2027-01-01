import {
  DesktopIpcClient,
  DesktopSyncStore,
  type SyncStoreState,
  type UnlistenFn,
} from "../../bridge";
import {
  SupervisorClient,
  buildSafeConfigPatch,
  classifySupervisorError,
  filterSupervisorLogs,
  redactSupervisorErrorText,
  type ClassifiedSupervisorError,
  type SupervisorConfigSpec,
  type SupervisorConfigValueEntry,
  type SupervisorLogItem,
  type SupervisorLogStreamFilter,
  type SupervisorStatus,
} from "../../bridge/supervisor_client";
import {
  createDefaultDesktopPrefs,
  createDefaultPowerGuardState,
  type DesktopDoctorSummary,
  type DesktopMemoryCandidateView,
  type DesktopMemoryDecisionResponse,
  type DesktopPrefs,
  type EdgeDockSide,
  type PanelTab,
  type PowerGuardState,
} from "../../types";

export type PanelBannerTone = "info" | "success" | "warn" | "error";

export interface PanelBanner {
  tone: PanelBannerTone;
  text: string;
}

export interface PanelState {
  activeTab: PanelTab;
  sync: SyncStoreState;
  prefs: DesktopPrefs;
  availablePacks: string[];
  powerState: PowerGuardState;

  memories: DesktopMemoryCandidateView[];
  memoriesLoading: boolean;
  memoriesError: string | null;
  memoryBanner: PanelBanner | null;
  memoryInFlightIds: number[];

  supervisorStatus: SupervisorStatus | null;
  supervisorError: ClassifiedSupervisorError | null;
  supervisorBusy: boolean;
  supervisorBanner: PanelBanner | null;

  configSchema: SupervisorConfigSpec[];
  configValues: Record<string, SupervisorConfigValueEntry>;
  configDraft: Record<string, string>;
  configFieldErrors: Record<string, string>;
  configLoading: boolean;
  configSaving: boolean;
  configBanner: PanelBanner | null;
  configNeedsRestartHint: boolean;

  logs: SupervisorLogItem[];
  logsLoading: boolean;
  logsError: ClassifiedSupervisorError | null;
  logStreamFilter: SupervisorLogStreamFilter;
  logKeyword: string;
  logAutoPoll: boolean;

  doctorSummary: DesktopDoctorSummary | null;
  doctorLoading: boolean;
  doctorError: string | null;

  settingsSaving: boolean;
  settingsBanner: PanelBanner | null;
}

export interface PanelControllerOptions {
  initialTab?: PanelTab;
  signal?: AbortSignal;
  logPollIntervalMs?: number;
  syncStore?: DesktopSyncStore;
  supervisor?: SupervisorClient;
}

export type PanelStateListener = (state: PanelState) => void;

const VALID_PANEL_TABS = new Set<PanelTab>([
  "interact",
  "overview",
  "models",
  "memory",
  "config",
  "logs",
  "settings",
]);

const DEFAULT_LOG_POLL_MS = 3500;

export function normalizePanelTab(raw: string | null | undefined): PanelTab {
  const cleaned = (raw ?? "").trim().toLowerCase() as PanelTab;
  if (VALID_PANEL_TABS.has(cleaned)) {
    return cleaned;
  }
  return "overview";
}

export function resolvePanelTab(search?: string): PanelTab {
  const query =
    search !== undefined
      ? search
      : typeof window !== "undefined"
        ? window.location.search
        : "";
  const params = new URLSearchParams(query);
  return normalizePanelTab(params.get("tab"));
}

function buildInitialDraft(
  schema: readonly SupervisorConfigSpec[],
  values: Readonly<Record<string, SupervisorConfigValueEntry>>,
): Record<string, string> {
  const draft: Record<string, string> = {};
  for (const spec of schema) {
    const entry = values[spec.key];
    if (spec.sensitive || entry?.is_sensitive === true) {
      // Never prefill sensitive inputs with secrets or mask literals.
      draft[spec.key] = "";
    } else if (entry && !entry.is_sensitive) {
      draft[spec.key] = entry.value;
    } else {
      draft[spec.key] = spec.default;
    }
  }
  return draft;
}

function mergeAvailablePacks(
  fromBundle: readonly string[] | undefined,
  currentPackId: string,
): string[] {
  const set = new Set<string>();
  if (Array.isArray(fromBundle)) {
    for (const pack of fromBundle) {
      const cleaned = pack.trim();
      if (cleaned) {
        set.add(cleaned);
      }
    }
  }
  if (currentPackId.trim()) {
    set.add(currentPackId.trim());
  }
  set.add("fallback_static");
  return [...set].sort((a, b) => {
    if (a === "fallback_static") return 1;
    if (b === "fallback_static") return -1;
    return a.localeCompare(b);
  });
}

function classifyMemoryIdempotentResult(
  action: "approve" | "reject",
  candidateId: number,
  resultText: string,
  ok: boolean,
): { banner: PanelBanner; removeLocally: boolean } {
  const code = resultText.trim().toLowerCase();

  if (code === "already_promoted" || code === "already_approved") {
    return {
      banner: {
        tone: "info",
        text: `候选 #${candidateId} 此前已审批通过，已自动同步列表。`,
      },
      removeLocally: true,
    };
  }
  if (code === "already_rejected" || code === "already_tombstoned") {
    return {
      banner: {
        tone: "info",
        text: `候选 #${candidateId} 此前已拒绝并写入墓碑，已自动同步列表。`,
      },
      removeLocally: true,
    };
  }
  if (code === "expired" || code === "not_found" || code === "missing") {
    return {
      banner: {
        tone: "warn",
        text: `候选 #${candidateId} 已过期或不存在，已从待审批列表移除。`,
      },
      removeLocally: true,
    };
  }

  if (ok) {
    if (action === "approve") {
      return {
        banner: {
          tone: "success",
          text: `候选 #${candidateId} 已通过并写入深度记忆，桌宠角标同步刷新中。`,
        },
        removeLocally: true,
      };
    }
    return {
      banner: {
        tone: "success",
        text: `候选 #${candidateId} 已拒绝并落入墓碑（永不复活），桌宠角标同步刷新中。`,
      },
      removeLocally: true,
    };
  }

  return {
    banner: {
      tone: "error",
      text: `候选 #${candidateId} 处理未完成：${resultText || "请稍后重试"}`,
    },
    removeLocally: false,
  };
}

export class PanelController {
  private readonly ipc: DesktopIpcClient;
  private readonly syncStore: DesktopSyncStore;
  private readonly supervisor: SupervisorClient;
  private readonly signal?: AbortSignal;
  private readonly logPollIntervalMs: number;

  private disposed = false;
  private started = false;
  private opGen = 0;

  private unsubSync: UnlistenFn | null = null;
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

    const defaultPrefs = createDefaultDesktopPrefs();
    this.state = {
      activeTab: options.initialTab ?? "overview",
      sync: this.syncStore.getState(),
      prefs: defaultPrefs,
      availablePacks: mergeAvailablePacks(undefined, defaultPrefs.pack_id),
      powerState: createDefaultPowerGuardState(),

      memories: [],
      memoriesLoading: false,
      memoriesError: null,
      memoryBanner: null,
      memoryInFlightIds: [],

      supervisorStatus: null,
      supervisorError: null,
      supervisorBusy: false,
      supervisorBanner: null,

      configSchema: [],
      configValues: {},
      configDraft: {},
      configFieldErrors: {},
      configLoading: false,
      configSaving: false,
      configBanner: null,
      configNeedsRestartHint: false,

      logs: [],
      logsLoading: false,
      logsError: null,
      logStreamFilter: "all",
      logKeyword: "",
      logAutoPoll: true,

      doctorSummary: null,
      doctorLoading: false,
      doctorError: null,

      settingsSaving: false,
      settingsBanner: null,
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
      ]);
    } else if (tab === "logs") {
      await Promise.all([this.refreshLogs(), this.refreshDoctor()]);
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

  // ==================== Tab 2: Memory Approval ====================

  async refreshMemories(limit = 20): Promise<void> {
    if (this.isDisposed()) {
      return;
    }
    const gen = this.opGen;
    this.patchState({ memoriesLoading: true, memoriesError: null });
    try {
      const res = await this.ipc.bridgeListPendingMemories(limit);
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      this.patchState({
        memories: Array.isArray(res.items) ? res.items : [],
        memoriesLoading: false,
        memoriesError: null,
      });
    } catch (err) {
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      this.patchState({
        memoriesLoading: false,
        memoriesError:
          err instanceof Error
            ? err.message
            : "无法读取待审批记忆列表，请检查核心桥接连接",
      });
    }
  }

  async approveMemory(
    candidateId: number,
  ): Promise<DesktopMemoryDecisionResponse | null> {
    return this.decideMemory("approve", candidateId);
  }

  async rejectMemory(
    candidateId: number,
  ): Promise<DesktopMemoryDecisionResponse | null> {
    return this.decideMemory("reject", candidateId);
  }

  private async decideMemory(
    action: "approve" | "reject",
    candidateId: number,
  ): Promise<DesktopMemoryDecisionResponse | null> {
    if (this.isDisposed() || this.inFlightCandidateIds.has(candidateId)) {
      return null;
    }
    const gen = this.opGen;
    this.inFlightCandidateIds.add(candidateId);
    this.patchState({
      memoryInFlightIds: [...this.inFlightCandidateIds],
    });

    try {
      const res =
        action === "approve"
          ? await this.ipc.bridgeApproveMemory(candidateId)
          : await this.ipc.bridgeRejectMemory(candidateId);

      if (this.isDisposed() || gen !== this.opGen) {
        return null;
      }

      const outcome = classifyMemoryIdempotentResult(
        action,
        candidateId,
        res.result ?? "",
        Boolean(res.ok),
      );
      const remaining = outcome.removeLocally
        ? this.state.memories.filter((item) => item.candidate_id !== candidateId)
        : this.state.memories;

      this.patchState({
        memories: remaining,
        memoryBanner: outcome.banner,
      });

      // Immediately refresh pending list and trigger bridge resync so pet corner glint updates.
      void this.syncStore.requestResync("manual");
      if (outcome.removeLocally) {
        void this.refreshMemories();
      }
      return res;
    } catch (err) {
      if (this.isDisposed() || gen !== this.opGen) {
        return null;
      }
      const message = err instanceof Error ? err.message : String(err);
      const lower = message.toLowerCase();
      if (
        lower.includes("already_promoted") ||
        lower.includes("already_approved") ||
        lower.includes("already_rejected") ||
        lower.includes("expired")
      ) {
        const matchedCode = lower.includes("already_promoted")
          ? "already_promoted"
          : lower.includes("already_approved")
            ? "already_approved"
            : lower.includes("already_rejected")
              ? "already_rejected"
              : "expired";
        const outcome = classifyMemoryIdempotentResult(
          action,
          candidateId,
          matchedCode,
          false,
        );
        this.patchState({
          memories: this.state.memories.filter(
            (item) => item.candidate_id !== candidateId,
          ),
          memoryBanner: outcome.banner,
        });
        void this.syncStore.requestResync("manual");
        void this.refreshMemories();
      } else {
        this.patchState({
          memoryBanner: {
            tone: "error",
            text: `候选 #${candidateId} 审批请求失败：${message}`,
          },
        });
      }
      return null;
    } finally {
      this.inFlightCandidateIds.delete(candidateId);
      if (!this.isDisposed() && gen === this.opGen) {
        this.patchState({
          memoryInFlightIds: [...this.inFlightCandidateIds],
        });
      }
    }
  }

  // ==================== Tab 3: Whitelisted Safe Config & Process Control ====================

  async refreshConfigAndStatus(): Promise<void> {
    if (this.isDisposed()) {
      return;
    }
    const gen = this.opGen;
    this.patchState({ configLoading: true });

    try {
      const [statusRes, configRes] = await Promise.all([
        this.supervisor.getStatus(),
        this.supervisor.getConfig(),
      ]);

      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }

      const nextPatch: Partial<PanelState> = {
        configLoading: false,
      };

      if (statusRes.ok) {
        nextPatch.supervisorStatus = statusRes.data;
        nextPatch.supervisorError = null;
        nextPatch.configNeedsRestartHint = Boolean(statusRes.data.pending_restart);
      } else {
        nextPatch.supervisorStatus = null;
        nextPatch.supervisorError = statusRes.error;
      }

      if (configRes.ok) {
        nextPatch.configSchema = configRes.data.schema;
        nextPatch.configValues = configRes.data.values;
        nextPatch.configDraft = buildInitialDraft(
          configRes.data.schema,
          configRes.data.values,
        );
        nextPatch.configFieldErrors = {};
      } else if (!statusRes.ok) {
        nextPatch.supervisorError = statusRes.error;
      } else {
        nextPatch.configBanner = {
          tone: "error",
          text: `${configRes.error.title}：${configRes.error.detail}`,
        };
      }

      this.patchState(nextPatch);
    } catch (err) {
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      const message = redactSupervisorErrorText(
        err instanceof Error ? err.message : String(err),
      );
      const classified = classifySupervisorError({
        ok: false,
        error: "supervisor_error",
        message,
      });
      this.patchState({
        configLoading: false,
        supervisorStatus: null,
        supervisorError: classified,
      });
    }
  }

  async refreshSupervisorStatus(): Promise<void> {
    if (this.isDisposed()) {
      return;
    }
    const gen = this.opGen;
    try {
      const res = await this.supervisor.getStatus();
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      if (res.ok) {
        this.patchState({
          supervisorStatus: res.data,
          supervisorError: null,
          configNeedsRestartHint: Boolean(res.data.pending_restart),
        });
      } else {
        this.patchState({
          supervisorStatus: null,
          supervisorError: res.error,
        });
      }
    } catch (err) {
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      const message = redactSupervisorErrorText(
        err instanceof Error ? err.message : String(err),
      );
      this.patchState({
        supervisorStatus: null,
        supervisorError: classifySupervisorError({
          ok: false,
          error: "supervisor_error",
          message,
        }),
      });
    }
  }

  setConfigDraftValue(key: string, value: string): void {
    if (this.isDisposed()) {
      return;
    }
    const nextErrors = { ...this.state.configFieldErrors };
    delete nextErrors[key];
    this.patchState({
      configDraft: {
        ...this.state.configDraft,
        [key]: value,
      },
      configFieldErrors: nextErrors,
    });
  }

  resetConfigDraft(): void {
    if (this.isDisposed()) {
      return;
    }
    this.patchState({
      configDraft: buildInitialDraft(
        this.state.configSchema,
        this.state.configValues,
      ),
      configFieldErrors: {},
      configBanner: null,
    });
  }

  async saveConfig(): Promise<boolean> {
    if (this.isDisposed() || this.state.configSaving) {
      return false;
    }
    const gen = this.opGen;

    const built = buildSafeConfigPatch(
      this.state.configSchema,
      this.state.configValues,
      this.state.configDraft,
    );
    if (!built.ok) {
      this.patchState({
        configFieldErrors: built.errors,
        configBanner: {
          tone: "error",
          text: "部分配置项未通过白名单校验，请先修正标红字段。",
        },
      });
      return false;
    }

    const patchKeys = Object.keys(built.patch);
    if (patchKeys.length === 0) {
      this.patchState({
        configFieldErrors: {},
        configBanner: {
          tone: "info",
          text: "未检测到变更项（敏感字段留空或保持掩码不会覆盖原值）。",
        },
      });
      return false;
    }

    const sensitiveKeySet = new Set<string>();
    for (const spec of this.state.configSchema) {
      if (spec.sensitive || this.state.configValues[spec.key]?.is_sensitive === true) {
        sensitiveKeySet.add(spec.key);
      }
    }
    const sensitiveValues = patchKeys
      .filter((key) => sensitiveKeySet.has(key))
      .map((key) => built.patch[key]);

    this.patchState({
      configSaving: true,
      configFieldErrors: {},
      configBanner: null,
    });

    let res: Awaited<ReturnType<SupervisorClient["updateConfig"]>>;
    try {
      res = await this.supervisor.updateConfig(built.patch, sensitiveValues);
    } catch (err) {
      if (this.isDisposed() || gen !== this.opGen) {
        return false;
      }
      const message = redactSupervisorErrorText(
        err instanceof Error ? err.message : String(err),
        sensitiveValues,
      );
      const classified = classifySupervisorError(
        { ok: false, error: "supervisor_error", message },
        null,
        sensitiveValues,
      );
      this.patchState({
        configSaving: false,
        configBanner: {
          tone: "error",
          text: `${classified.title}：${classified.detail}`,
        },
      });
      return false;
    }

    if (this.isDisposed() || gen !== this.opGen) {
      return false;
    }

    if (!res.ok) {
      this.patchState({
        configSaving: false,
        configBanner: {
          tone: "error",
          text: `${res.error.title}：${res.error.detail}`,
        },
      });
      return false;
    }

    const updatedCount = res.data.updated_keys.length || patchKeys.length;
    const needsRestart = Boolean(
      res.data.restart_required || res.data.pending_restart || built.restartRequired,
    );

    this.patchState({
      configSaving: false,
      configNeedsRestartHint: needsRestart,
      configBanner: {
        tone: needsRestart ? "warn" : "success",
        text: needsRestart
          ? `已保存 ${updatedCount} 项配置（Supervisor 已在写入前自动备份原配置文件）。部分项需重启核心进程后生效。`
          : `已保存 ${updatedCount} 项配置（Supervisor 已在写入前自动备份原配置文件），已即时生效。`,
      },
    });

    await this.refreshConfigAndStatus();
    if (!this.isDisposed() && gen === this.opGen && needsRestart) {
      this.patchState({ configNeedsRestartHint: true });
    }
    return true;
  }

  async startCore(): Promise<boolean> {
    return this.runProcessAction("start", () => this.supervisor.startCore());
  }

  async stopCore(): Promise<boolean> {
    return this.runProcessAction("stop", () => this.supervisor.stopCore());
  }

  async restartCore(): Promise<boolean> {
    return this.runProcessAction("restart", () => this.supervisor.restartCore());
  }

  async recoverFailedCore(): Promise<boolean> {
    return this.runProcessAction("recover", () =>
      this.supervisor.recoverFromFailed(),
    );
  }

  private async runProcessAction(
    action: "start" | "stop" | "restart" | "recover",
    invoker: () => ReturnType<SupervisorClient["startCore"]>,
  ): Promise<boolean> {
    if (this.isDisposed() || this.state.supervisorBusy) {
      return false;
    }
    const gen = this.opGen;
    this.patchState({
      supervisorBusy: true,
      supervisorBanner: null,
    });

    let res: Awaited<ReturnType<SupervisorClient["startCore"]>>;
    try {
      res = await invoker();
    } catch (err) {
      if (this.isDisposed() || gen !== this.opGen) {
        return false;
      }
      const message = redactSupervisorErrorText(
        err instanceof Error ? err.message : String(err),
      );
      const classified = classifySupervisorError({
        ok: false,
        error: "supervisor_error",
        message,
      });
      this.patchState({
        supervisorBusy: false,
        supervisorError: classified,
        supervisorBanner: {
          tone: "error",
          text: `${classified.title}：${classified.detail}`,
        },
      });
      return false;
    }

    if (this.isDisposed() || gen !== this.opGen) {
      return false;
    }

    if (!res.ok) {
      this.patchState({
        supervisorBusy: false,
        supervisorError: res.error,
        supervisorBanner: {
          tone: "error",
          text: `${res.error.title}：${res.error.detail}`,
        },
      });
      return false;
    }

    const labelByAction: Record<typeof action, string> = {
      start: "已发送启动指令",
      stop: "已停止核心进程",
      restart: "核心进程已完成重启",
      recover: "已完成人工确认并恢复启动核心进程",
    };

    this.patchState({
      supervisorBusy: false,
      supervisorStatus: res.data,
      supervisorError: null,
      configNeedsRestartHint: Boolean(res.data.pending_restart),
      supervisorBanner: {
        tone: "success",
        text: `${labelByAction[action]}（当前状态：${res.data.state}）。`,
      },
    });

    if (action !== "stop") {
      void this.syncStore.requestResync("manual");
    }
    return true;
  }

  // ==================== Tab 4: Redacted Logs & Doctor Summary ====================

  async refreshLogs(): Promise<void> {
    if (this.isDisposed() || this.state.logsLoading) {
      return;
    }
    const gen = this.opGen;
    this.patchState({ logsLoading: true });
    try {
      const res = await this.supervisor.getLogs();
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      if (res.ok) {
        this.patchState({
          logs: res.data,
          logsLoading: false,
          logsError: null,
        });
      } else {
        this.patchState({
          logsLoading: false,
          logsError: res.error,
        });
      }
    } catch (err) {
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      const message = redactSupervisorErrorText(
        err instanceof Error ? err.message : String(err),
      );
      this.patchState({
        logsLoading: false,
        logsError: classifySupervisorError({
          ok: false,
          error: "supervisor_error",
          message,
        }),
      });
    }
  }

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

  async refreshDoctor(): Promise<void> {
    if (this.isDisposed()) {
      return;
    }
    const gen = this.opGen;
    this.patchState({ doctorLoading: true, doctorError: null });
    try {
      const summary = await this.ipc.bridgeGetDoctorSummary();
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      this.patchState({
        doctorSummary: summary,
        doctorLoading: false,
        doctorError: null,
      });
    } catch (err) {
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      this.patchState({
        doctorLoading: false,
        doctorError:
          err instanceof Error
            ? err.message
            : "暂时无法获取 Doctor 只读自检摘要，请检查桥接连接",
      });
    }
  }

  // ==================== Tab 5: Desktop Local Settings ====================

  async refreshAvailablePacks(packId?: string): Promise<void> {
    if (this.isDisposed()) {
      return;
    }
    const gen = this.opGen;
    try {
      const bundle = await this.ipc.assetReadPackManifest(packId);
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      this.patchState({
        availablePacks: mergeAvailablePacks(
          bundle.available_packs,
          this.state.prefs.pack_id,
        ),
      });
    } catch {
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      this.patchState({
        availablePacks: mergeAvailablePacks(
          this.state.availablePacks,
          this.state.prefs.pack_id,
        ),
      });
    }
  }

  async saveLocalPrefs(patch: Partial<DesktopPrefs>): Promise<boolean> {
    if (this.isDisposed() || this.state.settingsSaving) {
      return false;
    }
    const gen = this.opGen;
    this.patchState({
      settingsSaving: true,
      settingsBanner: null,
    });

    try {
      const updated = await this.ipc.prefsSave(patch);
      if (this.isDisposed() || gen !== this.opGen) {
        return false;
      }
      this.patchState({
        prefs: updated,
        availablePacks: mergeAvailablePacks(
          this.state.availablePacks,
          updated.pack_id,
        ),
        settingsSaving: false,
        settingsBanner: {
          tone: "success",
          text: "桌面端本地偏好已保存（仅写入本地 prefs.json，不影响后台运行配置）。",
        },
      });
      if (patch.pack_id !== undefined) {
        void this.refreshAvailablePacks(updated.pack_id);
      }
      return true;
    } catch (err) {
      if (this.isDisposed() || gen !== this.opGen) {
        return false;
      }
      const message = err instanceof Error ? err.message : String(err);
      const isHotkeyError =
        patch.stealth_hotkey !== undefined || /hotkey|shortcut/i.test(message);
      this.patchState({
        settingsSaving: false,
        settingsBanner: {
          tone: "error",
          text: isHotkeyError
            ? `热键注册失败，已回滚并保留原热键（${this.state.prefs.stealth_hotkey}）：${message}`
            : `保存本地偏好失败：${message}`,
        },
      });
      return false;
    }
  }

  async toggleEdgeDock(side?: EdgeDockSide): Promise<void> {
    if (this.isDisposed()) {
      return;
    }
    const gen = this.opGen;
    try {
      const res = await this.ipc.windowToggleEdgeDock(side);
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      if (res) {
        this.patchState({
          prefs: {
            ...this.state.prefs,
            docked: res.docked,
            dock_side: res.dock_side,
          },
          settingsBanner: {
            tone: "success",
            text: res.docked
              ? `已切换至屏幕${res.dock_side === "left" ? "左侧" : "右侧"}贴边探头模式。`
              : "已恢复桌面自由悬浮模式。",
          },
        });
      }
    } catch (err) {
      if (this.isDisposed() || gen !== this.opGen) {
        return;
      }
      this.patchState({
        settingsBanner: {
          tone: "error",
          text:
            err instanceof Error
              ? `切换贴边状态失败：${err.message}`
              : "切换贴边状态失败",
        },
      });
    }
  }
}
