import type {
  DesktopIpcClient,
  DesktopSyncStore,
  SyncStoreState,
} from "../../bridge";
import type {
  ClassifiedSupervisorError,
  SupervisorClient,
  SupervisorConfigSpec,
  SupervisorConfigValueEntry,
  SupervisorLogItem,
  SupervisorLogStreamFilter,
  SupervisorStatus,
} from "../../bridge/supervisor_client";
import {
  createDefaultDesktopPrefs,
  createDefaultPowerGuardState,
  type DesktopDoctorSummary,
  type DesktopMemoryCandidateView,
  type DesktopPrefs,
  type PanelTab,
  type PowerGuardState,
  type TurnTraceItem,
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

  turnTracesEnabled: boolean;
  turnTraces: TurnTraceItem[];
  turnTracesLoading: boolean;
  turnTracesError: string | null;
  selectedTraceId: string | null;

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

export interface PanelActionContext {
  readonly ipc: DesktopIpcClient;
  readonly syncStore: DesktopSyncStore;
  readonly supervisor: SupervisorClient;
  readonly inFlightCandidateIds: Set<number>;
  isDisposed(): boolean;
  getOpGen(): number;
  getState(): PanelState;
  patchState(partial: Partial<PanelState>): void;
}

const VALID_PANEL_TABS = new Set<PanelTab>([
  "interact",
  "overview",
  "models",
  "memory",
  "config",
  "logs",
  "settings",
]);

export const DEFAULT_LOG_POLL_MS = 3500;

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

export function buildInitialDraft(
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

export function mergeAvailablePacks(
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

export function classifyMemoryIdempotentResult(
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

export function createInitialPanelState(
  initialTab: PanelTab,
  sync: SyncStoreState,
): PanelState {
  const defaultPrefs = createDefaultDesktopPrefs();
  return {
    activeTab: initialTab,
    sync,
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

    turnTracesEnabled: false,
    turnTraces: [],
    turnTracesLoading: false,
    turnTracesError: null,
    selectedTraceId: null,

    settingsSaving: false,
    settingsBanner: null,
  };
}

export function computeTabRenderKey(state: PanelState): string {
  switch (state.activeTab) {
    case "interact":
      return JSON.stringify([
        "interact",
        state.sync.connected,
        state.sync.resyncing,
        state.sync.lastError,
        state.sync.snapshot?.activity_mode,
        state.sync.snapshot?.levels,
      ]);
    case "overview":
      return JSON.stringify([
        "overview",
        state.sync.connected,
        state.sync.resyncing,
        state.sync.lastError,
        state.sync.snapshot,
      ]);
    case "models":
      return JSON.stringify([
        "models",
        state.sync.connected,
        state.sync.resyncing,
        state.sync.lastError,
        state.sync.snapshot?.token_budget,
        state.sync.snapshot?.provider_health,
        state.supervisorStatus,
        state.supervisorError,
        state.supervisorBusy,
        state.configSchema,
        state.configValues,
        state.configFieldErrors,
        state.configLoading,
        state.configSaving,
        state.configBanner,
        state.configNeedsRestartHint,
      ]);
    case "memory":
      return JSON.stringify([
        "memory",
        state.sync.connected,
        state.memories,
        state.memoriesLoading,
        state.memoriesError,
        state.memoryBanner,
        state.memoryInFlightIds,
      ]);
    case "config":
      return JSON.stringify([
        "config",
        state.supervisorStatus,
        state.supervisorError,
        state.supervisorBusy,
        state.supervisorBanner,
        state.configSchema,
        state.configValues,
        state.configFieldErrors,
        state.configLoading,
        state.configSaving,
        state.configBanner,
        state.configNeedsRestartHint,
        state.logs,
        state.logsLoading,
        state.logsError,
        state.logStreamFilter,
        state.logAutoPoll,
        state.doctorSummary,
        state.doctorLoading,
        state.doctorError,
        state.turnTracesEnabled,
        state.turnTraces,
        state.turnTracesLoading,
        state.turnTracesError,
        state.selectedTraceId,
      ]);
    case "logs":
      return JSON.stringify([
        "logs",
        state.logs,
        state.logsLoading,
        state.logsError,
        state.logStreamFilter,
        state.logAutoPoll,
        state.doctorSummary,
        state.doctorLoading,
        state.doctorError,
        state.turnTracesEnabled,
        state.turnTraces,
        state.turnTracesLoading,
        state.turnTracesError,
        state.selectedTraceId,
      ]);
    case "settings":
      return JSON.stringify([
        "settings",
        state.prefs,
        state.availablePacks,
        state.powerState,
        state.settingsSaving,
        state.settingsBanner,
      ]);
  }
}
